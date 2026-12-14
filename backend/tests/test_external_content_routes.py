"""#1111: model callers that read external content run on their own routes.

Each caller that used to borrow ``strategist_agent`` now names a registered
route whose spec states the real content origin (external content is
untrusted data, never instructions) and a workload that fits the work. Its
route receipt records that route, workload and origin. Everything else stays
as it was: the same text slot, capabilities, broker priority and spend
ledger; rows recorded before the move still name ``strategist_agent`` and
stay valid. Offline: no model call, no network.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from src.model_fabric.caller_context import (
    CANONICAL_ROUTE_SPECS,
    ROUTE_PREDECESSORS,
    build_canonical_inference_context,
    canonical_route_spec,
    route_lineage,
    stored_route_matches,
)
from src.model_fabric.configuration import route_slot_for_task_class
from src.model_fabric.contracts import InferenceWorkload
from src.security.trust_contract import AuthorityGrant, ContentOrigin, PrincipalType, TrustPrincipal
from tests.support.accounting import accounting_db  # noqa: F401


def _callers():
    """caller → (route the caller's own module names, workload, task class)."""
    from src.agent.presets import PRESETS
    from src.guardian import opportunity_runtime
    from src.model_fabric import near_tee_vertical
    from src.work_board import communication_contracts, dispatcher, triage
    from src.workflows import repo_repair
    return {
        "work_board_mail_reply_draft": (
            dispatcher._CAPABILITY_MODEL_ROUTES["work.mail-reply-draft.v1"], "mail_reply_draft",
            InferenceWorkload.INTERACTIVE, "report_synthesis"),
        "work_board_mail_reply_preset": (PRESETS["worker.mail_reply_draft"]["runtime_path"], "mail_reply_draft",
            InferenceWorkload.INTERACTIVE, "report_synthesis"),
        "communication_preparation_mail": (
            communication_contracts.COMMUNICATION_SOURCE_ROUTES["work.mail-reply-draft.v1"], "mail_reply_draft",
            InferenceWorkload.INTERACTIVE, "report_synthesis"),
        "work_board_meeting_prep": (
            dispatcher._CAPABILITY_MODEL_ROUTES["calendar.meeting-prep.v1"], "meeting_prep",
            InferenceWorkload.INTERACTIVE, "report_synthesis"),
        "work_board_meeting_prep_preset": (PRESETS["worker.meeting_prep"]["runtime_path"], "meeting_prep",
            InferenceWorkload.INTERACTIVE, "report_synthesis"),
        "communication_preparation_calendar": (
            communication_contracts.COMMUNICATION_SOURCE_ROUTES["calendar.meeting-prep.v1"], "meeting_prep",
            InferenceWorkload.INTERACTIVE, "report_synthesis"),
        "guardian_opportunity_assessment": (opportunity_runtime.ASSESSMENT_ROUTE, "guardian_opportunity_assessment",
            InferenceWorkload.BACKGROUND, "agent_reasoning"),
        "work_board_proposal": (triage._PROPOSAL_ROUTE, "work_board_proposal",
            InferenceWorkload.INTERACTIVE, "agent_reasoning"),
        "repository_repair_proposal": (repo_repair.REPO_REPAIR_RUNTIME_PATH, "repository_repair",
            InferenceWorkload.INTERACTIVE, "agent_reasoning"),
        "repository_repair_iteration": (near_tee_vertical.REPOSITORY_REPAIR_RUNTIME_PATH, "repository_repair",
            InferenceWorkload.INTERACTIVE, "agent_reasoning"),
    }


def test_each_external_content_caller_names_its_own_route():
    for caller, (named, route, _workload, _task_class) in _callers().items():
        assert named == route, caller
        assert named != "strategist_agent", caller


def test_each_route_states_external_untrusted_origin_and_keeps_the_strategist_slot():
    strategist = canonical_route_spec("strategist_agent")
    for _caller, (_named, route, workload, task_class) in _callers().items():
        spec = canonical_route_spec(route)
        assert spec.origin is ContentOrigin.EXTERNAL_UNTRUSTED
        assert spec.workload is workload
        assert spec.task_class == task_class
        # Same text slot and capabilities as before the move: same proofs,
        # same NEAR TEE / own-server provider, no new provider path.
        assert route_slot_for_task_class(spec.task_class) == route_slot_for_task_class(strategist.task_class) == "text"
        assert spec.capabilities == strategist.capabilities
        assert ROUTE_PREDECESSORS[route] == "strategist_agent"
    # Only the guardian's own decision (over canonical memory) stays on strategist_agent.
    assert strategist.origin is ContentOrigin.CANONICAL_MEMORY
    assert set(ROUTE_PREDECESSORS) == {"mail_reply_draft", "meeting_prep", "guardian_opportunity_assessment",
                                       "work_board_proposal", "repository_repair"}
    assert set(ROUTE_PREDECESSORS) <= set(CANONICAL_ROUTE_SPECS)


def test_stored_rows_naming_strategist_agent_still_match_their_new_route():
    for route in ROUTE_PREDECESSORS:
        assert route_lineage(route) == (route, "strategist_agent")
        assert stored_route_matches(route, route) is True
        assert stored_route_matches("strategist_agent", route) is True
        assert stored_route_matches("chat_agent", route) is False
        assert stored_route_matches(None, route) is False
    # A route without a predecessor accepts only itself.
    assert route_lineage("strategist_agent") == ("strategist_agent",)
    assert stored_route_matches("mail_reply_draft", "strategist_agent") is False
    assert stored_route_matches("meeting_prep", "mail_reply_draft") is False


def test_moved_routes_keep_the_strategist_broker_priority():
    from types import SimpleNamespace
    from src.model_fabric.gpu_admission import GpuPriority, priority_for_inference_context
    before = priority_for_inference_context(SimpleNamespace(runtime_path="strategist_agent", workload="background"))
    assert before is GpuPriority.ACCEPTED_SCHEDULED_GOAL
    for route in ROUTE_PREDECESSORS:
        spec = canonical_route_spec(route)
        assert priority_for_inference_context(SimpleNamespace(runtime_path=route, workload=spec.workload.value)) is before


def test_settings_route_specs_show_the_route_change():
    from src.api.model_fabric_settings import _route_spec_payload
    payload = _route_spec_payload()
    assert payload["mail_reply_draft"] == {"workload": "interactive", "content_origin": "external_untrusted",
                                           "task_class": "report_synthesis", "replaces": "strategist_agent"}
    assert payload["guardian_opportunity_assessment"]["workload"] == "background"
    assert payload["strategist_agent"] == {"workload": strategist_workload(), "content_origin": "canonical_memory",
                                           "task_class": canonical_route_spec("strategist_agent").task_class,
                                           "replaces": None}
    for route in ROUTE_PREDECESSORS:
        assert payload[route]["content_origin"] == "external_untrusted"
        assert payload[route]["replaces"] == "strategist_agent"


def strategist_workload() -> str:
    return canonical_route_spec("strategist_agent").workload.value


def test_receipt_without_content_origins_keeps_its_pre_1111_hash():
    from src.model_fabric.receipts import RouteReceipt, canonical_hash
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    legacy = RouteReceipt(receipt_id="route-legacy", request_id="request-legacy", route_decision_id="route:legacy",
        runtime_path="strategist_agent", workload="background", outcome="denied", egress_class="local_only",
        started_at=now, finished_at=now, latency_ms=0)
    body = legacy.as_safe_dict()
    assert "content_origins" not in body
    assert legacy.receipt_hash == canonical_hash(body)
    recorded = RouteReceipt(**{**legacy.__dict__, "content_origins": ("external_untrusted",)})
    assert recorded.as_safe_dict()["content_origins"] == ["external_untrusted"]
    assert recorded.receipt_hash != legacy.receipt_hash
    with pytest.raises(ValueError):
        RouteReceipt(**{**legacy.__dict__, "content_origins": ("external_untrusted", "external_untrusted")})


async def _stored_receipt(receipt_id: str):
    """The persisted receipt row read back by id, hash-checked as Settings reads it."""
    from sqlmodel import select
    from src.db.engine import get_session
    from src.db.models import ModelRouteReceiptRecord
    from src.model_fabric.repository import _route_from_record
    async with get_session() as db:
        record = (await db.execute(select(ModelRouteReceiptRecord).where(
            ModelRouteReceiptRecord.receipt_id == receipt_id))).scalar_one()
    receipt = _route_from_record(record, ())
    assert receipt.receipt_hash == record.receipt_hash
    return receipt


@pytest.mark.asyncio
async def test_each_caller_route_receipt_records_route_workload_and_origin(accounting_db, monkeypatch):  # noqa: F811
    """Per caller: the persisted route receipt names its route, workload and origin."""
    from tests.near_tee_support import write_near_tee_text_configuration
    from src.model_fabric.hooks import persist_denied_route
    from src.model_fabric.repository import model_fabric_repository
    write_near_tee_text_configuration()
    for caller, (named, route, workload, _task_class) in _callers().items():
        principal = TrustPrincipal(principal_id=f"operator:{caller}", principal_type=PrincipalType.OPERATOR,
            grants=(AuthorityGrant.MODEL_INFERENCE,), session_id=f"session-{caller}")
        context = build_canonical_inference_context(named, payload=[{"role": "user", "content": "external text"}],
            output_tokens=64, timeout_seconds=30, principal=principal, session_id=principal.session_id,
            request_id=f"request-{caller}")
        assert context.runtime_path == route
        assert context.workload is workload
        assert {item.origin for item in context.provenance} == {ContentOrigin.EXTERNAL_UNTRUSTED}
        result = await persist_denied_route(context=context, decision=None, reason_codes=("fixture_denied",))
        assert result.persisted is True, caller
        receipt = await _stored_receipt(result.receipt_id)
        assert receipt.request_id == f"request-{caller}", caller
        assert receipt.runtime_path == route
        assert receipt.workload == workload.value
        assert receipt.content_origins == ("external_untrusted",)
    # Nothing was written under strategist_agent.
    assert await model_fabric_repository.latest_route(runtime_path="strategist_agent") is None
