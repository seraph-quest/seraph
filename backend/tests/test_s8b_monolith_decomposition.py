"""Focused verification for Release 3 S8b backend monolith decomposition (#1520).

Verifies:
1. Structural LOC ceilings (< 3,000 lines) for ``memory/repository.py`` and
   ``work_board/dispatcher.py`` plus every extracted submodule.
2. Acyclic imports, zero new module-level mutable process state, and preserved
   clock-seam discipline across extracted dispatcher submodules.
3. Backward-compatible facade exports, mixin composition, anchored inventory
   methods, and dynamic monkeypatch propagation.
4. Direct unit coverage for extracted memory and dispatcher owners.
"""

from __future__ import annotations

import ast
from datetime import datetime, timezone
import importlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.db.models import MemoryEntityType, MemoryKind, MemoryStatus, WorkBoardStatus
from src.memory import (
    repository as memory_repository_module,
    repository_core,
    repository_m5,
    repository_mutations,
    repository_reads,
    repository_recovery,
)
from src.work_board import (
    dispatcher as dispatcher_module,
    dispatcher_admission,
    dispatcher_contracts,
    dispatcher_direct_adapters,
    dispatcher_direct_identity,
    dispatcher_lifecycle,
    dispatcher_reconciliation,
    dispatcher_v2_leaves,
)
from tests.support.process_state import scan_source_state

BACKEND_SRC = Path(__file__).resolve().parents[1] / "src"
MAX_MODULE_LINES = 3_000

SLICE_A_FILES = (
    "memory/repository.py",
    "memory/repository_core.py",
    "memory/repository_m5.py",
    "memory/repository_reads.py",
    "memory/repository_mutations.py",
    "memory/repository_recovery.py",
)

SLICE_B_FILES = (
    "work_board/dispatcher.py",
    "work_board/dispatcher_contracts.py",
    "work_board/dispatcher_v2_leaves.py",
    "work_board/dispatcher_lifecycle.py",
    "work_board/dispatcher_admission.py",
    "work_board/dispatcher_direct_adapters.py",
    "work_board/dispatcher_direct_identity.py",
    "work_board/dispatcher_reconciliation.py",
)

NEW_EXTRACTED_MODULES = (
    "src.memory.repository_core",
    "src.memory.repository_m5",
    "src.memory.repository_reads",
    "src.memory.repository_mutations",
    "src.memory.repository_recovery",
    "src.work_board.dispatcher_contracts",
    "src.work_board.dispatcher_v2_leaves",
    "src.work_board.dispatcher_lifecycle",
    "src.work_board.dispatcher_admission",
    "src.work_board.dispatcher_direct_adapters",
    "src.work_board.dispatcher_direct_identity",
    "src.work_board.dispatcher_reconciliation",
)


@pytest.mark.parametrize("relative_path", (*SLICE_A_FILES, *SLICE_B_FILES))
def test_decomposed_modules_are_under_loc_ceiling(relative_path: str) -> None:
    path = BACKEND_SRC / relative_path
    assert path.is_file(), f"missing decomposed module: {relative_path}"
    line_count = len(path.read_text(encoding="utf-8").splitlines())
    assert line_count < MAX_MODULE_LINES, (
        f"{relative_path} has {line_count} lines (ceiling {MAX_MODULE_LINES})"
    )


def test_extracted_modules_import_cleanly_and_register_zero_new_process_state() -> None:
    for module_name in NEW_EXTRACTED_MODULES:
        loaded = importlib.import_module(module_name)
        assert loaded is not None

    findings = scan_source_state()
    new_module_findings = [
        key
        for key in findings
        if any(key.startswith(f"{module_name}:") for module_name in NEW_EXTRACTED_MODULES)
    ]
    assert new_module_findings == []
    assert "src.memory.repository:memory_repository" in findings
    assert "src.work_board.dispatcher:_ACTIVE_WORKER_TASKS" in findings
    assert "src.work_board.dispatcher:_dispatcher" in findings


def test_extracted_dispatcher_submodules_preserve_clock_seam() -> None:
    """Extracted dispatcher submodules must read time through get_clock(), not raw datetime.now()."""
    for relative_path in SLICE_B_FILES:
        path = BACKEND_SRC / relative_path
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=relative_path)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if isinstance(node.func.value, ast.Name):
                    assert not (
                        node.func.value.id == "datetime" and node.func.attr in {"now", "utcnow"}
                    ), f"{relative_path}:{node.lineno} calls datetime.{node.func.attr}() directly"
                    assert not (
                        node.func.value.id == "time" and node.func.attr in {"time", "monotonic", "sleep"}
                    ), f"{relative_path}:{node.lineno} calls time.{node.func.attr}() directly"


def test_memory_repository_facade_composition_and_exports() -> None:
    repo_cls = memory_repository_module.MemoryRepository
    assert issubclass(repo_cls, repository_reads.MemoryRepositoryReadsMixin)
    assert issubclass(repo_cls, repository_mutations.MemoryRepositoryMutationsMixin)
    assert issubclass(repo_cls, repository_m5.MemoryRepositoryM5Mixin)
    assert issubclass(repo_cls, repository_recovery.MemoryRepositoryRecoveryMixin)
    assert isinstance(memory_repository_module.memory_repository, repo_cls)
    # Anchored in runtime_plugins/inventory.py
    assert "purge_pending_derived_vectors" in repo_cls.__dict__

    for symbol in (
        "MemoryRepository",
        "MemoryWriteResult",
        "MemorySourceWriteResult",
        "MemoryTombstoneWriteResult",
        "memory_repository",
        "tombstone_reconciliation_scope",
        "mark_derived_vector_purge_pending",
        "current_memory_record_summaries",
        "end_of_day_report_metadata",
        "is_end_of_day_report_episode",
        "_effect_mac_key",
        "_canonical_memory_deletion_marker",
        "_m5_rollback_binding_mac",
        "_m5_selection_binding_mac",
        "_recovery_authority",
    ):
        assert hasattr(memory_repository_module, symbol), f"missing export: {symbol}"


def test_dispatcher_facade_composition_and_exports() -> None:
    disp_cls = dispatcher_module.WorkBoardDispatcher
    assert issubclass(disp_cls, dispatcher_v2_leaves.DispatcherV2LeafMixin)
    assert issubclass(disp_cls, dispatcher_lifecycle.DispatcherLifecycleMixin)
    assert issubclass(disp_cls, dispatcher_admission.DispatcherAdmissionMixin)
    assert issubclass(disp_cls, dispatcher_direct_adapters.DispatcherDirectAdaptersMixin)
    assert issubclass(disp_cls, dispatcher_direct_identity.DispatcherDirectIdentityMixin)
    assert issubclass(disp_cls, dispatcher_reconciliation.DispatcherReconciliationMixin)
    assert isinstance(dispatcher_module._dispatcher, disp_cls)
    # Anchored in runtime_inference_inventory.json and runtime_plugins/inventory.py
    assert "_capability_preflight" in disp_cls.__dict__
    assert "_execute_direct_adapter" in disp_cls.__dict__

    for symbol in (
        "WorkBoardDispatcher",
        "CapabilitySpec",
        "TypedInputError",
        "ProcedureChildBinding",
        "REGISTERED_CAPABILITIES",
        "validate_capability_input",
        "registered_executor_id",
        "holds_goal_slot",
        "_parse_typed_input",
        "_github_approval_block_projection",
        "_ACTIVE_WORKER_TASKS",
        "_BOARD_DRAFT_CALL",
        "_RESEARCH_CANCEL_WORKER_WAIT_SECONDS",
        "_dispatcher",
        "require_dispatch_active",
        "run_work_board_dispatch",
    ):
        assert hasattr(dispatcher_module, symbol), f"missing export: {symbol}"


def test_memory_repository_monkeypatch_propagation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(memory_repository_module, "_effect_mac_key", lambda: b"s8b-key-alpha")
    key_alpha = repository_m5._m5_rollback_binding_key_id()
    sel_alpha = repository_m5._m5_selection_binding_key_id()

    monkeypatch.setattr(memory_repository_module, "_effect_mac_key", lambda: b"s8b-key-beta")
    key_beta = repository_m5._m5_rollback_binding_key_id()
    sel_beta = repository_m5._m5_selection_binding_key_id()

    assert key_alpha != key_beta
    assert sel_alpha != sel_beta
    assert len(key_alpha) == 24
    assert len(sel_alpha) == 24


def test_board_draft_call_matches_reviewed_worker_presets() -> None:
    from src.agent.presets import PRESETS

    draft_call = dict(dispatcher_module._BOARD_DRAFT_CALL)
    assert draft_call == {"temperature": 0.2, "max_tokens": 2048}
    assert "timeout_seconds" not in draft_call
    for preset_id in ("worker.mail_reply_draft", "worker.meeting_prep"):
        preset = PRESETS[preset_id]
        assert str(draft_call["temperature"]) == preset["temperature"]
        assert str(draft_call["max_tokens"]) == preset["max_tokens"]
    assert (
        dispatcher_module._RESEARCH_CANCEL_WORKER_WAIT_SECONDS
        == dispatcher_contracts._DEFAULT_RESEARCH_CANCEL_WORKER_WAIT_SECONDS
        == 5
    )


def test_dispatcher_monkeypatch_propagation(monkeypatch: pytest.MonkeyPatch) -> None:
    sentinel_payload = {"file_path": "artifacts/sentinel.md"}
    monkeypatch.setattr(dispatcher_module, "_parse_typed_input", lambda _task: sentinel_payload)
    monkeypatch.setattr(dispatcher_module, "_RESEARCH_CANCEL_WORKER_WAIT_SECONDS", 1.25)

    fake_task = SimpleNamespace(task_id="t-1")
    assert dispatcher_contracts._resolve_parse_typed_input(fake_task) == sentinel_payload
    assert dispatcher_contracts._resolve_research_cancel_wait_seconds() == 1.25


def test_memory_core_reads_m5_and_recovery_helpers_directly() -> None:
    assert repository_core._coerce_enum("active", MemoryStatus) is MemoryStatus.active
    assert repository_core._normalize_entity_key("  Alice   Smith ", MemoryEntityType.person) == "person:alice smith"
    assert repository_core._name_contains_requested_tokens("Project Alpha Beta", "alpha beta") is True
    assert repository_core._name_contains_requested_tokens("Project Alpha", "beta") is False

    meta: dict[str, object] = {}
    repository_core.mark_derived_vector_purge_pending(meta)
    assert meta[repository_core.DERIVED_VECTOR_PURGE_KEY] == repository_core.DERIVED_VECTOR_PURGE_PENDING
    assert isinstance(meta[repository_core.DERIVED_VECTOR_PURGE_TOKEN_KEY], str)

    stamp = datetime(2026, 12, 20, 8, 30, 0, tzinfo=timezone.utc)
    cursor = repository_reads._encode_memory_record_cursor(stamp, "mem-42")
    decoded_stamp, decoded_id = repository_reads._decode_memory_record_cursor(cursor) or (None, None)
    assert decoded_stamp == stamp
    assert decoded_id == "mem-42"
    with pytest.raises(ValueError, match="opaque memory record cursor"):
        repository_reads._decode_memory_record_cursor("%%%invalid%%%")

    assert repository_reads._escape_memory_record_query(r"a%b_c\d") == r"a\%b\_c\\d"
    assert repository_reads._memory_record_reference("artifacts/report.md") == "artifacts/report.md"
    assert repository_reads._memory_record_reference("../escape.md") is None
    assert repository_reads._memory_record_reference("https://example.com") is None
    assert repository_reads._memory_record_bounded_text("abcdef", max_length=4) == ("abcd", True)
    assert repository_reads._memory_record_bounded_text("abc", max_length=4) == ("abc", False)

    assert repository_m5._m5_recovery_id("prop-1", field_name="proposal_id") == "prop-1"
    with pytest.raises(ValueError, match="proposal_id"):
        repository_m5._m5_recovery_id("bad id with spaces!", field_name="proposal_id")

    assert (
        repository_recovery._bounded_recovery_float(
            0.75,
            default=0.5,
            field_name="confidence",
            memory_id="mem-1",
            minimum=0.0,
            maximum=1.0,
        )
        == 0.75
    )
    assert (
        repository_recovery._bounded_recovery_float(
            1.5,
            default=0.5,
            field_name="confidence",
            memory_id="mem-1",
            minimum=0.0,
            maximum=1.0,
        )
        == 1.0
    )
    with pytest.raises(ValueError, match="confidence"):
        repository_recovery._bounded_recovery_float(
            "not-a-number",
            default=0.5,
            field_name="confidence",
            memory_id="mem-1",
            minimum=0.0,
            maximum=1.0,
        )


@pytest.mark.asyncio
async def test_memory_repository_end_to_end_read_write_tombstone(async_db) -> None:
    created = await memory_repository_module.memory_repository.create_memory(
        content="Decomposed repository retains canonical persistence semantics.",
        kind=MemoryKind.fact,
        summary="Decomposed repository check",
        source_session_id="s8b-owner",
    )
    fetched = await memory_repository_module.memory_repository.get_memory(created.memory_id)
    assert fetched is not None
    assert fetched.summary == "Decomposed repository check"

    records = await memory_repository_module.memory_repository.list_memory_records(
        owner_session_id="s8b-owner",
        limit=10,
    )
    assert records["total_count"] == 1
    assert records["records"][0]["id"] == created.memory_id

    tombstoned = await memory_repository_module.memory_repository.mark_memory_tombstoned(
        created.memory_id,
        actor="operator:s8b",
        reason="s8b verification",
    )
    assert tombstoned.created is True
    assert await memory_repository_module.memory_repository.get_memory(created.memory_id) is None


def test_dispatcher_contracts_identity_and_reconciliation_helpers_directly() -> None:
    assert dispatcher_contracts._as_mapping({"a": 1}) == {"a": 1}
    assert dispatcher_contracts._as_mapping("not-a-map") == {}
    assert dispatcher_contracts._mapping_field({"lease": {"owner": "svc"}}, "lease") == {"owner": "svc"}
    assert dispatcher_contracts._mapping_field(None, "lease") == {}
    assert dispatcher_contracts._as_list([1, 2]) == [1, 2]
    assert dispatcher_contracts._as_list(None) == []

    validated = dispatcher_contracts.validate_capability_input(
        dispatcher_contracts.GOAL_SNAPSHOT_CAPABILITY,
        {"file_path": "artifacts/goal-summary.md"},
    )
    assert validated == {"file_path": "artifacts/goal-summary.md"}

    with pytest.raises(dispatcher_contracts.TypedInputError) as exc_info:
        dispatcher_contracts.validate_capability_input(
            dispatcher_contracts.GOAL_SNAPSHOT_CAPABILITY,
            {"file_path": "artifacts/goal-summary.md", "owner_principal_id": "forged"},
        )
    assert exc_info.value.code == "typed_input_authority_field"

    assert dispatcher_contracts.registered_executor_id(dispatcher_contracts.GOAL_SNAPSHOT_CAPABILITY) is not None
    assert dispatcher_contracts.registered_executor_id("unknown.capability.v999") is None
    assert dispatcher_contracts._preflight_recovery_action("goal_snapshot_criterion_missing") == "configure_goal_success_criterion"
    assert dispatcher_contracts._preflight_recovery_action("other_error") == "restore_prerequisite"
    assert dispatcher_contracts._lease({"lease": {"owner": "runner-1", "fencing_token": 7}}) == ("runner-1", 7)
    assert dispatcher_contracts._lease({"lease": {"owner": "runner-1", "fencing_token": "bad"}}) == ("runner-1", None)

    blocked_task = SimpleNamespace(
        status=WorkBoardStatus.blocked,
        capability_id="work.mail-reply-draft.v1",
        idempotency_scope="work-board-attempt",
        block_reason="timeout",
        block_kind="transient",
    )
    linked_attempt = SimpleNamespace(
        workflow_run_id="run-123",
        ended_at=datetime(2026, 12, 20, tzinfo=timezone.utc),
    )
    assert dispatcher_contracts.holds_goal_slot(blocked_task, linked_attempt) is True
    assert dispatcher_contracts.holds_goal_slot(blocked_task, None) is False

    assert dispatcher_direct_identity.DispatcherDirectIdentityMixin._adapter_job_id({"job_id": "job-9"}) == "job-9"
    assert (
        dispatcher_direct_identity.DispatcherDirectIdentityMixin._adapter_job_id(
            {"job": {"run_identity": "run-7"}}
        )
        == "run-7"
    )
    assert dispatcher_direct_identity.DispatcherDirectIdentityMixin._adapter_job_id({}) is None

    valid_projection = {
        "run_identity": "job-1",
        "effects": [
            {
                "receipt_kind": "readback",
                "status": "succeeded",
                "effect_type": "workspace_file",
                "verified": True,
                "target_path": "artifacts/out.md",
                "target_digest": "a" * 64,
                "readback_id": "rb-1",
                "artifact_id": "art-1",
                "verified_at": "2026-12-20T08:00:00Z",
                "details": {"verified": True},
            }
        ],
    }
    readback = dispatcher_reconciliation.DispatcherReconciliationMixin._workflow_readback(
        valid_projection,
        "job-1",
    )
    assert readback is not None
    assert readback["readback_id"] == "rb-1"
    assert readback["artifact_id"] == "art-1"
    assert (
        dispatcher_reconciliation.DispatcherReconciliationMixin._workflow_readback(
            valid_projection,
            "job-other",
        )
        is None
    )


@pytest.mark.asyncio
async def test_dispatcher_extracted_lifecycle_admission_v2_and_direct_adapter_helpers() -> None:
    from src.work_board.repository import BoardError
    from src.workflows.job_runtime import DurableJobError

    # dispatcher_lifecycle: _attempt_parent_handoffs validates digest & bounds
    empty_attempt = SimpleNamespace(parent_handoff_context_json="[]", parent_handoff_digest=None)
    assert dispatcher_lifecycle.DispatcherLifecycleMixin._attempt_parent_handoffs(empty_attempt) == []
    bad_digest_attempt = SimpleNamespace(
        parent_handoff_context_json='[{"handoff_id":"h-1","parent_task_id":"p-1"}]',
        parent_handoff_digest="0" * 64,
    )
    with pytest.raises(dispatcher_contracts.TypedInputError) as exc_info:
        dispatcher_lifecycle.DispatcherLifecycleMixin._attempt_parent_handoffs(bad_digest_attempt)
    assert exc_info.value.code == "handoff_binding_invalid"

    # dispatcher_v2_leaves: _build_procedure_child_binding rejects mismatched step ids fail-closed
    parent_projection = {
        "job_id": "routine-parent-1",
        "goal_id": "goal-1",
        "goal_revision": 1,
        "operator_session_id": "sess-1",
        "owner": {"principal_id": "op-1"},
        "lease": {"owner": "service:work-board", "fencing_token": 2},
        "declared_authority": {
            "principal": "op-1",
            "session_id": "sess-1",
            "template_id": "tpl-1",
            "routine_version": 1,
            "board_task_id": "parent-task-1",
            "board_attempt_id": "parent-attempt-1",
            "board_task_revision": 1,
            "board_fencing_token": 3,
        },
    }
    child_task = SimpleNamespace(
        task_id="child-task-1",
        owner_principal_id="op-1",
        owner_session_id="sess-1",
        goal_id="goal-1",
        goal_revision=1,
        task_revision=2,
        input_artifact_id="art-in-1",
        typed_input_digest="b" * 64,
    )
    child_attempt = SimpleNamespace(attempt_id="child-attempt-1", fencing_token=1)
    with pytest.raises(DurableJobError, match="procedure_child_step_invalid"):
        dispatcher_v2_leaves.DispatcherV2LeafMixin._build_procedure_child_binding(
            parent=parent_projection,
            step={"step_id": "wrong_step", "capability_id": "browser.public-task.v1", "capability_version": "1"},
            descriptor={"plan_digest": "c" * 64, "plan": {"template_id": "tpl-1"}},
            child_id="child-job-1",
            child_task=child_task,
            child_attempt=child_attempt,
            input_payload={"url": "https://example.com"},
            child_admission_task_revision=2,
        )

    # dispatcher_admission: _effective_runtime returns 30s directly for opportunity-preference tasks
    disp = dispatcher_module.WorkBoardDispatcher()
    opp_task = SimpleNamespace(capability_id="memory.opportunity-preference.v1", pipeline_operation_id=None)
    assert await disp._effective_runtime(opp_task) == 30

    # dispatcher_direct_adapters: _validate_communication_preparation_binding rejects invalid capability kind
    with pytest.raises(BoardError) as board_exc:
        await disp._validate_communication_preparation_binding(
            child_task,
            child_attempt,
            {},
            "work.goal-snapshot-to-file.v1",
            None,
            SimpleNamespace(),
        )
    assert board_exc.value.code == "communication_source_kind_invalid"
