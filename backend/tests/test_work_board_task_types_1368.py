"""GET /api/work-board/task-types: the Work menu, read from the registry (#1368).

The list is compared with the dispatcher's own registry, never with a literal
list, so a capability that leaves the registry leaves the menu too.
"""
from __future__ import annotations

import dataclasses
import re
import socket

import pytest
from sqlalchemy import select

from config.settings import settings
from src.api import work_board as work_board_api
from src.db.models import AuditEvent, WorkBoardAttempt, WorkBoardEvent, WorkBoardInputArtifact, WorkBoardTask
from src.work_board.authored_packages import capability_spec
from src.work_board.dispatcher import REGISTERED_CAPABILITIES
from src.work_board.task_types import (
    AUTHORED,
    BLOCKED_REASON,
    BOARD,
    BUILTIN,
    OPERATOR_TASK_TYPES,
    TASK_SERVICE_INACTIVE,
    listed_task_types,
)

PATH = "/api/work-board/task-types"
SERVICE_TYPES = {entry.id for entry in OPERATOR_TASK_TYPES if entry.needs_task_service}


@pytest.fixture
def task_service(monkeypatch):
    """The typed task service as running; only its presence is read."""
    monkeypatch.setattr(work_board_api.dispatcher, "general_tasks", object())


def _by_id(response) -> dict[str, dict]:
    assert response.status_code == 200, response.text
    return {item["id"]: item for item in response.json()["task_types"]}


def test_every_offered_builtin_type_is_registered_as_task_input():
    # A capability renamed or retired in the registry fails here instead of
    # quietly vanishing from Work.
    for entry in OPERATOR_TASK_TYPES:
        assert entry.registry in {BUILTIN, AUTHORED, BOARD}
        if entry.registry == BUILTIN:
            spec = REGISTERED_CAPABILITIES.get(entry.capability_id)
            assert spec is not None, entry.id
            assert spec.input_category == "task", entry.id
        else:
            assert entry.capability_id is None, entry.id
    assert len({entry.id for entry in OPERATOR_TASK_TYPES}) == len(OPERATOR_TASK_TYPES)


@pytest.mark.asyncio
async def test_lists_exactly_the_types_the_registry_lets_an_operator_create(client, task_service):
    response = await client.get(PATH)
    items = response.json()["task_types"]
    expected = listed_task_types(REGISTERED_CAPABILITIES)
    assert [item["id"] for item in items] == [entry.id for entry in expected]
    for item, entry in zip(items, expected):
        assert item["capability_id"] == entry.capability_id
        if entry.capability_id is not None:
            # The spec validate_capability_input checks before it accepts task input.
            assert capability_spec(entry.capability_id).input_category == "task"
        assert item["available"] is True and item["unavailable_reason"] is None
        assert set(item) == {"id", "label", "description", "capability_id", "available", "unavailable_reason"}


@pytest.mark.asyncio
async def test_a_capability_that_leaves_the_registry_leaves_the_menu(client, task_service, monkeypatch):
    removed = next(entry for entry in OPERATOR_TASK_TYPES if entry.registry == BUILTIN and not entry.needs_task_service)
    monkeypatch.delitem(REGISTERED_CAPABILITIES, removed.capability_id)
    items = _by_id(await client.get(PATH))
    assert removed.id not in items
    assert set(items) == {entry.id for entry in listed_task_types(REGISTERED_CAPABILITIES)}


@pytest.mark.asyncio
async def test_a_capability_registered_for_the_scheduler_only_is_not_offered(client, task_service, monkeypatch):
    entry = next(entry for entry in OPERATOR_TASK_TYPES if entry.id == "calendar-prep")
    spec = REGISTERED_CAPABILITIES[entry.capability_id]
    monkeypatch.setitem(REGISTERED_CAPABILITIES, entry.capability_id, dataclasses.replace(spec, input_category="scheduler"))
    assert entry.id not in _by_id(await client.get(PATH))


@pytest.mark.asyncio
async def test_a_blocked_registration_is_listed_unavailable_with_a_plain_reason(client, task_service, monkeypatch):
    entry = next(entry for entry in OPERATOR_TASK_TYPES if entry.id == "browser")
    spec = REGISTERED_CAPABILITIES[entry.capability_id]
    monkeypatch.setitem(REGISTERED_CAPABILITIES, entry.capability_id, dataclasses.replace(spec, blocked_reason="adapter_blocked"))
    item = _by_id(await client.get(PATH))[entry.id]
    assert item["available"] is False
    assert item["unavailable_reason"] == BLOCKED_REASON


@pytest.mark.asyncio
async def test_types_that_need_the_task_service_say_so_while_it_is_not_running(client, monkeypatch):
    assert SERVICE_TYPES
    monkeypatch.setattr(work_board_api.dispatcher, "general_tasks", None)
    items = _by_id(await client.get(PATH))
    for type_id, item in items.items():
        if type_id in SERVICE_TYPES:
            assert (item["available"], item["unavailable_reason"]) == (False, TASK_SERVICE_INACTIVE)
        else:
            assert (item["available"], item["unavailable_reason"]) == (True, None)


@pytest.mark.asyncio
async def test_requires_operator_authentication(client, monkeypatch):
    monkeypatch.setattr(settings, "operator_auth_allow_unauthenticated_tests", False)
    monkeypatch.setattr(settings, "operator_auth_secret", "task-types-test-secret")
    response = await client.get(PATH, headers={"origin": "http://localhost:3001"})
    assert response.status_code == 401
    assert "task_types" not in response.text


@pytest.mark.asyncio
async def test_is_read_only_and_contacts_no_provider(client, async_db, task_service, monkeypatch):
    def no_network(sock, address):
        if isinstance(address, tuple):
            raise AssertionError("the task-type list must contact no provider")
        return original_connect(sock, address)

    original_connect = socket.socket.connect
    monkeypatch.setattr(socket.socket, "connect", no_network)

    async def counts():
        found = []
        async with async_db() as db:
            for model in (WorkBoardTask, WorkBoardEvent, WorkBoardAttempt, WorkBoardInputArtifact, AuditEvent):
                found.append(len((await db.execute(select(model))).all()))
        return tuple(found)

    before = await counts()
    assert (await client.get(PATH)).status_code == 200
    assert await counts() == before


@pytest.mark.asyncio
async def test_labels_and_descriptions_are_plain_words(client, task_service):
    internal = re.compile(r"capabilit|dispatcher|registry|artifact|dossier|typed|bounded|idempoten|executor|"
                          r"native|seam|\.v1|formatter", re.IGNORECASE)
    for item in (await client.get(PATH)).json()["task_types"]:
        for text in (item["label"], item["description"]):
            assert text.strip() == text and text
            assert not re.search(r"[A-Za-z0-9]_[A-Za-z0-9]", text), text
            assert not internal.search(text), text
            # Uppercase only for acronyms such as JSON; never a shouted label.
            assert text != text.upper(), text
        assert len(item["label"]) <= 40 and len(item["description"]) <= 140
