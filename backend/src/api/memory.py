import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from fastapi import APIRouter
from fastapi import HTTPException
from fastapi import Query
from fastapi import Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from src.approval.runtime import reset_runtime_context, set_runtime_context
from src.auth.cancellation import RuntimeRevokedError, assert_runtime_not_revoked
from src.auth.service import bind_operator_principal, is_memory_operator
from src.db.models import MemoryEntityType, MemoryKind, MemoryStatus
from src.extensions.capability_execution import CapabilityJournalError
from src.memory.benchmark import build_guardian_memory_benchmark_report
from src.memory.control import (
    _apply_provider_quarantine_overlay,
    apply_memory_live_control_action,
    audit_memory,
    correct_memory,
    export_memory_recovery as export_memory_recovery_control,
    forget_memory,
    get_memory_live_controls_snapshot,
    list_memory_audit_receipts,
    list_memory_proposals,
    list_work_board_decision_receipts,
    create_memory_proposal,
    apply_memory_proposal_action,
    m5_registered_capability_contracts,
    memory_operator_policy_payload,
    memory_recovery_status,
    pin_memory,
    rebuild_memory_recovery as rebuild_memory_recovery_control,
    restore_memory_recovery as restore_memory_recovery_control,
)
from src.memory.decay import summarize_memory_reconciliation_state
from src.memory.entity_wiki import (
    DEFAULT_GRAPH_NODE_LIMIT,
    MAX_GRAPH_NODE_LIMIT,
    WikiCategory,
    get_entity_wiki_service,
)
from src.memory.providers import list_memory_provider_inventory
from src.memory.repository import memory_repository
from src.memory.procedure_preferences import ProcedurePreferenceActionRequest
from src.memory.task_lessons import LessonRequest, LessonAutoPolicyRequest, create_task_lesson, inspect_task_lesson, eligible_lesson_source, set_automatic_lesson_policy
from src.memory.task_methods import TaskMethodReview, inspect_method, review_method
from src.memory.task_method_invocation import TaskMethodInvoke, invoke_method
from src.memory.task_lessons import ResearchMethodRequest, create_research_method
from src.guardian.opportunity_preferences import OpportunityPreferenceActionRequest

router = APIRouter()


@router.post("/memory/research-methods", status_code=201)
async def post_research_method(http_request: Request, request: ResearchMethodRequest):
    authenticated_memory_context(http_request)
    from src.work_board.repository import BoardError
    try:
        return await create_research_method(http_request.state.operator, request)
    except BoardError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": str(exc)}) from exc


@router.get("/memory/task-methods/{proposal_id}")
async def get_task_method(http_request: Request, proposal_id: str):
    authenticated_memory_context(http_request)
    from src.work_board.repository import BoardError
    try:
        return await inspect_method(http_request.state.operator, proposal_id)
    except BoardError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": str(exc)}) from exc


@router.post("/memory/task-methods/actions")
async def post_task_method_action(http_request: Request, request: TaskMethodReview):
    authenticated_memory_context(http_request)
    from src.work_board.repository import BoardError
    try:
        return await review_method(http_request.state.operator, request)
    except BoardError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": str(exc)}) from exc


@router.post("/memory/task-methods/{proposal_id}/invoke", status_code=201)
async def post_task_method_invoke(http_request: Request, proposal_id: str, request: TaskMethodInvoke):
    authenticated_memory_context(http_request)
    from src.work_board.repository import BoardError
    from src.work_board.dispatcher import _dispatcher
    try:
        if _dispatcher.general_tasks is None:
            raise BoardError("general_task_inactive", "Task service inactive", status_code=503)
        return await invoke_method(http_request.state.operator, proposal_id, request, _dispatcher.general_tasks)
    except (ValueError, TypeError, KeyError) as exc:
        raise HTTPException(status_code=422, detail={"code": "method_invocation_invalid",
            "message": "Supply the exact current method and declared ordinary parameters"}) from exc
    except BoardError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": str(exc)}) from exc


@router.post("/memory/task-lessons", status_code=201)
async def post_task_lesson(http_request: Request, request: LessonRequest):
    authenticated_memory_context(http_request)
    from src.work_board.repository import BoardError
    try:
        return await create_task_lesson(http_request.state.operator, request)
    except BoardError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": str(exc)}) from exc


@router.get("/memory/task-lessons/{proposal_id}")
async def get_task_lesson(http_request: Request, proposal_id: str):
    authenticated_memory_context(http_request)
    from src.work_board.repository import BoardError
    try:
        return await inspect_task_lesson(http_request.state.operator, proposal_id)
    except BoardError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": str(exc)}) from exc


@router.get("/memory/task-lessons/sources/{task_id}")
async def get_task_lesson_source(http_request: Request, task_id: str):
    authenticated_memory_context(http_request)
    from src.work_board.repository import BoardError
    try:
        return await eligible_lesson_source(http_request.state.operator, task_id)
    except BoardError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": str(exc)}) from exc


@router.post("/memory/task-lessons/automatic-policy/{task_id}")
async def post_automatic_lesson_policy(http_request: Request, task_id: str, request: LessonAutoPolicyRequest):
    authenticated_memory_context(http_request)
    from src.work_board.repository import BoardError
    try:
        return await set_automatic_lesson_policy(http_request.state.operator, task_id, request)
    except BoardError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": str(exc)}) from exc


class FactProposalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entity_id: str = Field(min_length=1, max_length=64)
    predicate: str = Field(min_length=1, max_length=32)
    value_text: str = Field(min_length=1, max_length=2_000)
    object_entity_id: str | None = Field(default=None, min_length=1, max_length=64)
    corrects_fact_id: str | None = Field(default=None, min_length=1, max_length=64)
    # The operator's own request id; the source of an operator-stated fact.
    request_id: str = Field(min_length=1, max_length=128)


class FactRevisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=1)
    expected_preview_digest: str = Field(min_length=64, max_length=64)
    value_text: str = Field(min_length=1, max_length=2_000)


class FactReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: str = Field(min_length=1, max_length=16)
    expected_revision: int = Field(ge=1)
    expected_preview_digest: str = Field(min_length=64, max_length=64)


@asynccontextmanager
async def _fact_errors():
    from src.memory.entity_wiki_rollups import EntityWikiRollupError
    from src.memory.facts import FactReviewError
    try:
        yield
    except (FactReviewError, EntityWikiRollupError) as exc:
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code}) from exc


@router.post("/memory/fact-proposals", status_code=201)
async def post_fact_proposal(http_request: Request, request: FactProposalRequest):
    """Propose one operator-stated fact for review (#1313). Writes no fact."""
    authenticated_memory_context(http_request)
    from src.memory.facts import FactCandidate, propose_fact
    async with _fact_errors():
        return await propose_fact(http_request.state.operator, FactCandidate(
            entity_id=request.entity_id, predicate=request.predicate, value_text=request.value_text,
            object_entity_id=request.object_entity_id, corrects_fact_id=request.corrects_fact_id,
            source_kind="operator", source_ref=request.request_id, extractor="operator"))


@router.get("/memory/fact-proposals")
async def get_fact_proposals(
    http_request: Request,
    entity_id: str | None = Query(default=None, max_length=64),
    status: str = Query(default="proposed", pattern="^(proposed|accepted|rejected|withdrawn)$"),
    limit: int = Query(default=50, ge=1, le=50),
    cursor: str | None = Query(default=None, max_length=512),
):
    authenticated_memory_context(http_request)
    from src.memory.facts import list_fact_proposals
    async with _fact_errors():
        return await list_fact_proposals(http_request.state.operator, entity_id=entity_id, status=status,
                                         limit=limit, cursor=cursor)


@router.post("/memory/fact-proposals/{proposal_id}/revise")
async def post_fact_proposal_revision(http_request: Request, proposal_id: str, request: FactRevisionRequest):
    """Stage an edited value as the next revision; the operator then reviews that revision."""
    authenticated_memory_context(http_request)
    from src.memory.facts import revise_fact_proposal
    async with _fact_errors():
        return await revise_fact_proposal(http_request.state.operator, proposal_id,
                                          expected_revision=request.expected_revision,
                                          expected_preview_digest=request.expected_preview_digest,
                                          value_text=request.value_text)


@router.post("/memory/fact-proposals/{proposal_id}/review")
async def post_fact_proposal_review(http_request: Request, proposal_id: str, request: FactReviewRequest):
    """Accept or reject the exact proposal revision the operator saw."""
    authenticated_memory_context(http_request)
    from src.memory.facts import review_fact_proposal
    async with _fact_errors():
        return await review_fact_proposal(http_request.state.operator, proposal_id, action=request.action,
                                          expected_revision=request.expected_revision,
                                          expected_preview_digest=request.expected_preview_digest)


class OwnerEntityAnchorRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    canonical_name: str = Field(min_length=1, max_length=160)
    entity_type: MemoryEntityType = MemoryEntityType.person


@router.post("/memory/entities", status_code=201)
async def post_owner_entity(http_request: Request, request: OwnerEntityAnchorRequest):
    """Create or replay an owner-isolated entity anchor (#1313)."""
    authenticated_memory_context(http_request)
    from src.memory.facts import ensure_owner_entity
    async with _fact_errors():
        return await ensure_owner_entity(
            http_request.state.operator,
            canonical_name=request.canonical_name,
            entity_type=request.entity_type,
        )


@router.get("/memory/entities")
async def get_owner_entities(
    http_request: Request,
    limit: int = Query(default=50, ge=1, le=50),
):
    """List explicit owner-anchored entities for the authenticated operator (#1313)."""
    authenticated_memory_context(http_request)
    from src.memory.facts import list_owner_entities
    async with _fact_errors():
        return await list_owner_entities(http_request.state.operator, limit=limit)


@router.get("/memory/entities/{entity_id}/facts")
async def get_entity_facts(
    http_request: Request,
    entity_id: str,
    include_history: bool = False,
    limit: int = Query(default=50, ge=1, le=50),
    cursor: str | None = Query(default=None, max_length=512),
):
    """One entity's facts with every source, paged; 404 unless the reader has a fact or proposal on it."""
    authenticated_memory_context(http_request)
    from src.memory.facts import read_entity_facts
    async with _fact_errors():
        return await read_entity_facts(http_request.state.operator, entity_id, include_history=include_history,
                                       limit=limit, cursor=cursor)


class WikiFactEditRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value_text: str = Field(min_length=1, max_length=500)
    expected_revision: int = Field(ge=1)
    request_id: str | None = Field(default=None, min_length=1, max_length=128)
    object_entity_id: str | None = Field(default=None, min_length=1, max_length=64)
    update_object_entity: bool = False


class WikiExtractSourceKind(StrEnum):
    MEMORY = "memory"
    CONNECTOR_ITEM = "connector_item"


class WikiRollupPeriod(StrEnum):
    DAILY = "daily"
    WEEKLY = "weekly"


class WikiRollupGenerateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    period: WikiRollupPeriod
    period_key: str | None = Field(default=None, min_length=1, max_length=16)


class WikiExtractSourceItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_id: str = Field(min_length=1, max_length=128)
    text: str | None = Field(default=None, max_length=24_576)
    connector_id: str | None = Field(default=None, min_length=1, max_length=64)


class WikiExtractProposalsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    consented: StrictBool = False
    source_kind: WikiExtractSourceKind
    entity_id: str = Field(min_length=1, max_length=64)
    object_entity_id: str | None = Field(default=None, min_length=1, max_length=64)
    source_ids: list[str] = Field(default_factory=list, max_length=50)
    items: list[WikiExtractSourceItem] = Field(default_factory=list, max_length=50)
    max_candidates: int = Field(default=8, ge=1, le=50)


@router.get("/memory/wiki/entities")
async def get_wiki_entities(
    http_request: Request,
    category: WikiCategory | None = None,
    q: str | None = Query(default=None, max_length=200),
    limit: int = Query(default=50, ge=1, le=50),
):
    """List owner-anchored Entity Wiki summaries grouped by People/Projects/Repos/Decisions (#1313)."""
    authenticated_memory_context(http_request)
    async with _fact_errors():
        return await get_entity_wiki_service().list_entities(
            http_request.state.operator,
            category=category,
            query=q,
            limit=limit,
        )


@router.get("/memory/wiki/graph")
async def get_wiki_graph(
    http_request: Request,
    category: WikiCategory | None = None,
    entity_id: str | None = Query(default=None, max_length=64),
    q: str | None = Query(default=None, max_length=200),
    limit: int = Query(default=DEFAULT_GRAPH_NODE_LIMIT, ge=1, le=MAX_GRAPH_NODE_LIMIT),
):
    """Return typed EntityGraphEdge knowledge-graph links for owner-anchored entities (#1318)."""
    authenticated_memory_context(http_request)
    async with _fact_errors():
        return await get_entity_wiki_service().get_entity_graph(
            http_request.state.operator,
            category=category,
            entity_id=entity_id,
            query=q,
            limit=limit,
        )


@router.get("/memory/wiki/entities/{entity_id}")
async def get_wiki_entity_page(
    http_request: Request,
    entity_id: str,
    include_history: bool = True,
):
    """Render one owner-anchored Entity Wiki Markdown page with inline provenance citations (#1313)."""
    authenticated_memory_context(http_request)
    async with _fact_errors():
        return await get_entity_wiki_service().get_entity_page(
            http_request.state.operator,
            entity_id,
            include_history=include_history,
        )


@router.patch("/memory/wiki/entities/{entity_id}/facts/{fact_id}")
async def patch_wiki_entity_fact(
    http_request: Request,
    entity_id: str,
    fact_id: str,
    request: WikiFactEditRequest,
):
    """Operator-reviewed correction of one active Entity Wiki fact through canonical memory/facts.py."""
    authenticated_memory_context(http_request)
    async with _fact_errors():
        return await get_entity_wiki_service().edit_entity_fact(
            http_request.state.operator,
            entity_id,
            fact_id,
            value_text=request.value_text,
            expected_revision=request.expected_revision,
            request_id=request.request_id,
            object_entity_id=request.object_entity_id,
            keep_object_entity=not request.update_object_entity,
        )


@router.delete("/memory/wiki/entities/{entity_id}/facts/{fact_id}")
async def delete_wiki_entity_fact(
    http_request: Request,
    entity_id: str,
    fact_id: str,
    expected_revision: int = Query(..., ge=1),
    reason: str = Query(default="operator_forget", min_length=1, max_length=64),
):
    """Operator-reviewed retraction (forget) of one active Entity Wiki fact."""
    authenticated_memory_context(http_request)
    async with _fact_errors():
        return await get_entity_wiki_service().forget_entity_fact(
            http_request.state.operator,
            entity_id,
            fact_id,
            expected_revision=expected_revision,
            reason=reason,
        )


@router.get("/memory/wiki/rollups")
async def get_wiki_rollups(
    http_request: Request,
    period: str | None = Query(default=None, max_length=16),
    limit: int = Query(default=50, ge=1, le=200),
):
    """List archived Entity Wiki summary rollups strictly for the authenticated operator."""
    authenticated_memory_context(http_request)
    from src.db.engine import get_session
    from src.memory.entity_wiki_rollups import EntityWikiRollupError, RollupPeriod, list_entity_wiki_rollups
    from src.memory.facts import _owner

    async with _fact_errors():
        parsed_period: RollupPeriod | None = None
        if period is not None:
            try:
                parsed_period = RollupPeriod(period.strip().lower())
            except ValueError as exc:
                raise EntityWikiRollupError("rollup_period_invalid", 422) from exc
        async with get_session() as db:
            owner = await _owner(db, http_request.state.operator)
        rollups = await asyncio.to_thread(
            list_entity_wiki_rollups,
            owner,
            period=parsed_period,
            limit=limit,
        )
        return {
            "rollups": [item.to_dict() for item in rollups],
            "total": len(rollups),
        }


@router.post("/memory/wiki/rollups/generate")
async def post_wiki_rollup_generate(
    http_request: Request,
    request: WikiRollupGenerateRequest,
):
    """Generate and atomically archive one deterministic Entity Wiki rollup for the authenticated operator."""
    authenticated_memory_context(http_request)
    from src.db.engine import get_session
    from src.memory.entity_wiki_rollups import EntityWikiRollupError, RollupPeriod, generate_entity_wiki_rollup
    from src.memory.facts import _owner

    async with _fact_errors():
        parsed_period = RollupPeriod(request.period.value)
        async with get_session() as db:
            owner = await _owner(db, http_request.state.operator)
        rollup = await generate_entity_wiki_rollup(
            owner,
            parsed_period,
            period_key=request.period_key,
        )
        return rollup.to_dict()


class WikiAutoExtractConsentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: StrictBool
    default_entity_id: str | None = Field(default=None, min_length=1, max_length=64)
    include_memory: StrictBool | None = None
    include_connector_items: StrictBool | None = None


@router.get("/memory/wiki/auto-extract/consent")
async def get_wiki_auto_extract_consent(http_request: Request):
    """Read per-owner opt-in consent and watermark state for zero-LLM daily extraction (#1313)."""
    authenticated_memory_context(http_request)
    from src.memory.entity_wiki_extraction import get_extraction_consent
    async with _fact_errors():
        return await get_extraction_consent(http_request.state.operator)


@router.put("/memory/wiki/auto-extract/consent")
async def put_wiki_auto_extract_consent(
    http_request: Request,
    request: WikiAutoExtractConsentRequest,
):
    """Update per-owner opt-in consent for zero-LLM daily proposal-only extraction (#1313)."""
    authenticated_memory_context(http_request)
    from src.memory.entity_wiki_extraction import set_extraction_consent
    update_default_entity = "default_entity_id" in request.model_fields_set
    async with _fact_errors():
        return await set_extraction_consent(
            http_request.state.operator,
            enabled=request.enabled,
            default_entity_id=request.default_entity_id,
            update_default_entity=update_default_entity,
            include_memory=request.include_memory,
            include_connector_items=request.include_connector_items,
        )


@router.post("/memory/wiki/extract-proposals", status_code=201)
async def post_wiki_extract_proposals(
    http_request: Request,
    request: WikiExtractProposalsRequest,
):
    """Deterministically extract cited fact proposals from consented owned sources (proposal-only, zero LLM).

    Any caller-supplied ``items[].text`` is ignored in favor of authoritative
    database readback so unowned or forged excerpts can never be staged.
    """
    authenticated_memory_context(http_request)
    if request.consented is not True:
        raise HTTPException(
            status_code=403,
            detail={"code": "extraction_consent_required"},
        )

    from sqlalchemy import select
    from sqlmodel import col

    from src.db.engine import get_session
    from src.db.models import ConnectorEvidence, Memory, MemoryTombstone
    from src.memory.facts import (
        _FORGOTTEN_MEMORY_SENTINEL,
        FactReviewError,
        FactSourceKind,
        _decrypt_connector_evidence_in_session,
        _entity_for_owner,
        _memory_owner,
        _owner,
        _principal_belongs_to_owner,
        _writer,
        extract_facts_from_connector_evidence,
        extract_facts_from_memory_records,
        propose_fact_in_session,
    )

    ordered_ids: list[str] = []
    seen_ids: set[str] = set()
    for raw_id in request.source_ids:
        clean_id = str(raw_id or "").strip()
        if clean_id and clean_id not in seen_ids:
            seen_ids.add(clean_id)
            ordered_ids.append(clean_id)
    for item in request.items:
        clean_id = str(item.source_id or "").strip()
        if clean_id and clean_id not in seen_ids:
            seen_ids.add(clean_id)
            ordered_ids.append(clean_id)

    if not ordered_ids:
        raise HTTPException(status_code=422, detail={"code": "extraction_sources_required"})

    async with _fact_errors():
        source_kind = FactSourceKind(request.source_kind.value)

        proposals: list[dict[str, Any]] = []
        skipped: list[dict[str, str]] = []
        async with get_session() as db:
            await _writer(db)
            owner = await _owner(db, http_request.state.operator)
            actor = http_request.state.operator.principal.principal_id
            # Fail closed on unowned/missing entities before scanning sources (no 201-vs-404 oracle).
            await _entity_for_owner(db, owner, request.entity_id)
            if request.object_entity_id is not None:
                await _entity_for_owner(
                    db, owner, request.object_entity_id, "fact_object_entity_unavailable"
                )

            candidates = []
            if source_kind is FactSourceKind.MEMORY:
                owned_memories: list[Memory] = []
                for mem_id in ordered_ids:
                    memory = await db.get(Memory, mem_id)
                    tombstone = await db.scalar(
                        select(col(MemoryTombstone.id))
                        .where(col(MemoryTombstone.memory_id) == mem_id)
                        .limit(1)
                    )
                    if (
                        memory is None
                        or memory.status != MemoryStatus.active
                        or tombstone is not None
                        or memory.content == _FORGOTTEN_MEMORY_SENTINEL
                        or await _memory_owner(db, memory) != owner
                    ):
                        skipped.append({"source_ref": mem_id, "reason": "fact_source_unavailable"})
                        continue
                    owned_memories.append(memory)
                if owned_memories:
                    candidates = extract_facts_from_memory_records(
                        owned_memories,
                        entity_id=request.entity_id,
                        object_entity_id=request.object_entity_id,
                        max_candidates=request.max_candidates,
                    )
            else:
                remaining = request.max_candidates
                for evidence_id in ordered_ids:
                    if remaining <= 0:
                        break
                    evidence = await db.get(ConnectorEvidence, evidence_id)
                    if (
                        evidence is None
                        or evidence.body_cipher is None
                        or evidence.purged_at is not None
                        or not await _principal_belongs_to_owner(db, owner, evidence.owner_principal_id)
                    ):
                        skipped.append({"source_ref": evidence_id, "reason": "fact_source_unavailable"})
                        continue
                    decrypted = await _decrypt_connector_evidence_in_session(db, evidence)
                    if decrypted is None:
                        skipped.append({"source_ref": evidence_id, "reason": "fact_source_unavailable"})
                        continue
                    extracted = extract_facts_from_connector_evidence(
                        evidence.evidence_id,
                        decrypted,
                        entity_id=request.entity_id,
                        connector_id=evidence.connector_id,
                        object_entity_id=request.object_entity_id,
                        max_candidates=remaining,
                    )
                    candidates.extend(extracted)
                    remaining -= len(extracted)

            for candidate in candidates:
                try:
                    staged = await propose_fact_in_session(db, owner, actor, candidate)
                except FactReviewError as exc:
                    if exc.code in {
                        "fact_claim_already_active",
                        "fact_claim_pending",
                        "fact_request_conflict",
                    }:
                        skipped.append(
                            {
                                "source_ref": candidate.source_ref,
                                "predicate": candidate.predicate,
                                "reason": exc.code,
                            }
                        )
                        continue
                    raise
                proposals.append(staged)

        return {
            "source_kind": source_kind.value,
            "consented": True,
            "memory_status": "proposal_only",
            "proposals": proposals,
            "skipped": skipped,
            "proposed_count": len(proposals),
            "skipped_count": len(skipped),
        }


class MemoryCorrectionRequest(BaseModel):
    content: str = Field(min_length=1)
    kind: str = "fact"
    summary: str | None = None
    corrects_memory_id: str | None = None
    source_session_id: str | None = None
    actor: str = "operator"
    source_role: str = "operator"
    reason: str | None = None
    confidence: float = 0.95
    importance: float = 0.9
    privacy_boundary: str | None = None
    metadata: dict[str, object] | None = None


class MemoryPinRequest(BaseModel):
    actor: str = "operator"
    reason: str | None = None
    privacy_boundary: str | None = None


class MemoryForgetRequest(BaseModel):
    actor: str = "operator"
    reason: str | None = None
    mode: str = "archive"
    privacy_boundary: str | None = None


class MemoryAuditRequest(BaseModel):
    actor: str = "operator"
    reason: str | None = None


class MemoryLiveControlActionRequest(BaseModel):
    action: str
    acknowledged: bool = False
    acknowledge_rollback_boundary: bool = False
    owner_session_id: str | None = None
    actor: str = "operator"
    reason: str | None = None
    memory_id: str | None = None
    provider_name: str | None = None
    outcome: str | None = None
    privacy_boundary: str | None = None


class MemoryRecoveryRequest(BaseModel):
    owner_session_id: str | None = None
    source_session_id: str | None = None
    source_role: str = "operator"
    actor: str = "operator"
    limit: int = Field(default=10_000, ge=1, le=10_000)


class MemoryRestoreRequest(BaseModel):
    archive: dict[str, Any]
    owner_session_id: str | None = None
    source_session_id: str | None = None
    source_role: str = "operator"
    actor: str = "operator"


class MemoryTaskProposalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(min_length=1, max_length=512)
    expected_task_revision: int = Field(ge=1)
    attempt_id: str = Field(min_length=1, max_length=512)


class MemoryTaskProposalActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: str = Field(min_length=1, max_length=32)
    expected_revision: int = Field(ge=1)
    expected_preview_text_digest: str | None = Field(default=None, min_length=64, max_length=64)
    expected_task_revision: int = Field(ge=1)
    expected_goal_revision: int = Field(ge=1)
    edited_text: str | None = Field(default=None, max_length=2_000)
    decision_effect: str | None = Field(default=None, max_length=64)
    preferred_capability_id: str | None = Field(default=None, min_length=1, max_length=160)
    corrects_memory_id: str | None = Field(default=None, min_length=1, max_length=255)
    reason: str | None = Field(default=None, max_length=500)


@dataclass(frozen=True)
class AuthenticatedMemoryContext:
    actor: str
    session_id: str
    source_role: str = "operator"


def authenticated_memory_context(
    request: Request,
    *,
    requested_owner_session_id: str | None = None,
    requested_source_session_id: str | None = None,
    requested_source_role: str | None = None,
) -> AuthenticatedMemoryContext:
    """Return the middleware-bound operator identity for memory mutations.

    The actor fields remain accepted in request models for wire compatibility,
    but caller input never supplies canonical memory authority or audit
    identity. The test-only middleware bypass supplies the same principal
    contract as a real authenticated session.
    """

    operator = getattr(request.state, "operator", None)
    principal = getattr(operator, "principal", None)
    principal_id = str(getattr(principal, "principal_id", "") or "").strip()
    session_id = str(getattr(operator, "session_id", "") or "").strip()
    if not is_memory_operator(operator):
        raise HTTPException(status_code=401, detail={"code": "authentication_required"})
    requested_sessions = {
        str(candidate).strip()
        for candidate in (requested_owner_session_id, requested_source_session_id)
        if str(candidate or "").strip()
    }
    if requested_sessions and requested_sessions != {session_id}:
        raise HTTPException(
            status_code=403,
            detail={"code": "memory_owner_session_forbidden"},
        )
    source_role = str(requested_source_role or "operator").strip().lower()
    if source_role != "operator":
        raise HTTPException(
            status_code=403,
            detail={"code": "memory_source_role_forbidden"},
        )
    return AuthenticatedMemoryContext(
        actor=principal_id,
        session_id=session_id,
        source_role=source_role,
    )


def authenticated_memory_actor(request: Request) -> str:
    return authenticated_memory_context(request).actor


async def _require_memory_owner(memory_id: str, session_id: str) -> None:
    """Reject cross-session control before invoking a canonical mutation."""

    memory = await memory_repository.get_memory(memory_id)
    if memory is None:
        return
    bound_session = str(memory.source_session_id or "").strip()
    if not bound_session:
        raise HTTPException(
            status_code=403,
            detail={"code": "memory_owner_session_unbound"},
        )
    if bound_session != session_id:
        raise HTTPException(
            status_code=403,
            detail={"code": "memory_owner_session_forbidden"},
        )


def _live_control_acknowledgement(request: MemoryLiveControlActionRequest) -> bool:
    if str(request.action or "").strip().lower() == "rollback_memory":
        return request.acknowledge_rollback_boundary
    return request.acknowledged or request.acknowledge_rollback_boundary


@router.get("/memory/records")
async def get_memory_records(
    http_request: Request,
    limit: int = Query(default=20, ge=1, le=50),
    cursor: str | None = Query(default=None, max_length=512),
    q: str | None = Query(default=None, max_length=200),
    kind: MemoryKind | None = None,
    status: MemoryStatus = MemoryStatus.active,
):
    """Read the authenticated operator's canonical memory library page."""

    context = authenticated_memory_context(http_request)
    from src.auth.ownership import selected_read_scopes
    try:
        return await memory_repository.list_memory_records(
            owner_session_id=context.session_id,
            limit=limit,
            cursor=cursor,
            query=q,
            kind=kind,
            status=status,
            recovered_read_scopes=await selected_read_scopes(http_request.state.operator, "memory"),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/memory/records/{memory_id}")
async def get_memory_record(http_request: Request, memory_id: str):
    """Read one owner-scoped canonical memory record without an existence hint."""

    context = authenticated_memory_context(http_request)
    from src.auth.ownership import selected_read_scopes, RECOVERED_FIELDS
    recovered = await selected_read_scopes(http_request.state.operator, "memory")
    record = await memory_repository.get_memory_record(
        owner_session_id=recovered.get(memory_id, context.session_id),
        memory_id=memory_id,
    )
    if record is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "memory_record_not_found"},
        )
    if memory_id in recovered:
        record.update(RECOVERED_FIELDS)
    return record


async def list_memory_providers(*, owner_session_id: str | None = None):
    """Build the provider inventory with an optional reconciliation scope.

    Internal maintenance and benchmark callers may omit the owner scope and
    retain the existing global diagnostic summary.  The HTTP route below
    always supplies the authenticated operator session, so its reconciliation
    payload is owner-filtered and content-free.
    """

    payload = list_memory_provider_inventory()
    if owner_session_id:
        payload = _apply_provider_quarantine_overlay(
            payload,
            owner_session_id=owner_session_id,
        )
    reconciliation = await summarize_memory_reconciliation_state(
        owner_session_id=owner_session_id,
        content_free=owner_session_id is not None,
    )
    payload["canonical_memory_reconciliation"] = reconciliation
    payload["guardian_memory_benchmark"] = await build_guardian_memory_benchmark_report(
        run_suite=False,
        reconciliation=reconciliation,
    )
    return payload


@router.get("/memory/providers")
async def list_memory_providers_route(http_request: Request):
    context = authenticated_memory_context(http_request)
    return await list_memory_providers(owner_session_id=context.session_id)


@router.get("/memory/operator-policy")
async def get_memory_operator_policy():
    return memory_operator_policy_payload()


@router.get("/memory/live-controls")
async def get_memory_live_controls(
    http_request: Request,
    limit: int = 8,
    owner_session_id: str | None = None,
):
    context = authenticated_memory_context(
        http_request,
        requested_owner_session_id=owner_session_id,
    )
    return await get_memory_live_controls_snapshot(
        limit=limit,
        owner_session_id=context.session_id,
    )


@router.get("/memory/guardian-memory-live-control")
async def get_guardian_memory_live_control(
    http_request: Request,
    limit: int = 8,
    owner_session_id: str | None = None,
):
    context = authenticated_memory_context(
        http_request,
        requested_owner_session_id=owner_session_id,
    )
    return await get_memory_live_controls_snapshot(
        limit=limit,
        owner_session_id=context.session_id,
    )


@router.post("/memory/live-controls/actions")
async def post_memory_live_control_action(
    http_request: Request,
    request: MemoryLiveControlActionRequest,
):
    try:
        context = authenticated_memory_context(
            http_request,
            requested_owner_session_id=request.owner_session_id,
        )
        if request.memory_id:
            await _require_memory_owner(request.memory_id, context.session_id)
        async with _bound_recovery_runtime(http_request, context):
            return await apply_memory_live_control_action(
                action=request.action,
                acknowledged=_live_control_acknowledgement(request),
                actor=context.actor,
                reason=request.reason,
                owner_session_id=context.session_id,
                memory_id=request.memory_id,
                provider_name=request.provider_name,
                outcome=request.outcome,
                privacy_boundary=request.privacy_boundary,
                authenticated_session_id=context.session_id,
                source_role=context.source_role,
            )
    except HTTPException:
        raise
    except PermissionError as exc:
        raise HTTPException(
            status_code=403,
            detail={"code": "memory_authority_forbidden", "reason": str(exc)},
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/memory/guardian-memory-live-control/actions")
async def post_guardian_memory_live_control_action(
    http_request: Request,
    request: MemoryLiveControlActionRequest,
):
    return await post_memory_live_control_action(http_request, request)


@router.post("/memory/corrections")
async def create_memory_correction(http_request: Request, request: MemoryCorrectionRequest):
    try:
        context = authenticated_memory_context(
            http_request,
            requested_source_session_id=request.source_session_id,
            requested_source_role=request.source_role,
        )
        if request.corrects_memory_id:
            await _require_memory_owner(request.corrects_memory_id, context.session_id)
        return await correct_memory(
            content=request.content,
            kind=request.kind,
            summary=request.summary,
            corrects_memory_id=request.corrects_memory_id,
            source_session_id=context.session_id,
            actor=context.actor,
            reason=request.reason,
            confidence=request.confidence,
            importance=request.importance,
            privacy_boundary=request.privacy_boundary,
            metadata=request.metadata,
            authenticated_session_id=context.session_id,
            source_role=context.source_role,
        )
    except HTTPException:
        raise
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail={"code": "memory_authority_forbidden", "reason": str(exc)}) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/memory/task-proposals", status_code=201)
async def create_memory_task_proposal(
    http_request: Request,
    request: MemoryTaskProposalRequest,
):
    """Create one owner/session-fenced proposal from a verified Done card."""

    context = authenticated_memory_context(http_request)
    try:
        result = await create_memory_proposal(
            owner_principal_id=context.actor,
            owner_session_id=context.session_id,
            task_id=request.task_id,
            expected_task_revision=request.expected_task_revision,
            attempt_id=request.attempt_id,
        )
        if result.get("error_code") in {
            "accepted_binding_unavailable",
            "decision_receipt_signing_unavailable",
        }:
            raise HTTPException(
                status_code=503,
                detail={"code": result["error_code"], "proposal": result},
            )
        return result
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail={"code": "memory_owner_session_forbidden"}) from exc
    except ValueError as exc:
        code = str(exc)
        status = 409 if code in {
            "source_not_verified",
            "stale_task_revision",
            "proposal_source_binding_conflict",
        } else 400
        raise HTTPException(status_code=status, detail={"code": code}) from exc


@router.get("/memory/task-proposals")
async def get_memory_task_proposals(
    http_request: Request,
    task_id: str | None = None,
):
    context = authenticated_memory_context(http_request)
    return {
        "proposals": await list_memory_proposals(
            owner_principal_id=context.actor,
            owner_session_id=context.session_id,
            task_id=task_id,
        )
    }


@router.get("/memory/task-decision-capabilities")
async def get_memory_task_decision_capabilities(http_request: Request):
    """List registered typed inputs available for proposal-only comparison."""

    authenticated_memory_context(http_request)
    return {"capabilities": m5_registered_capability_contracts()}


@router.get("/memory/procedure-preferences/{proposal_id}")
async def get_procedure_preference(http_request: Request, proposal_id: str):
    authenticated_memory_context(http_request)
    from src.memory.procedure_preferences import inspect_preference
    from src.work_board.repository import BoardError
    try:
        return await inspect_preference(http_request.state.operator, proposal_id)
    except BoardError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": str(exc)}) from exc


@router.post("/memory/procedure-preferences/{proposal_id}/actions")
async def act_on_procedure_preference(http_request: Request, proposal_id: str, request: ProcedurePreferenceActionRequest):
    authenticated_memory_context(http_request)
    from src.memory.procedure_preferences import apply_preference_action
    from src.work_board.repository import BoardError
    try:
        return await apply_preference_action(http_request.state.operator, proposal_id, request)
    except BoardError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": str(exc)}) from exc


@router.get("/memory/opportunity-preferences/{proposal_id}")
async def get_opportunity_preference(http_request: Request, proposal_id: str):
    authenticated_memory_context(http_request)
    from src.guardian.opportunity_preferences import inspect_preference
    from src.work_board.repository import BoardError
    try:
        return await inspect_preference(http_request.state.operator, proposal_id)
    except BoardError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": str(exc)}) from exc
    except CapabilityJournalError as exc:
        raise HTTPException(status_code=503, detail={"code": "source_baseline_integrity_unverifiable"}) from exc
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=409, detail={"code": "opportunity_preference_binding_unverifiable"}) from exc


@router.post("/memory/opportunity-preferences/{proposal_id}/actions")
async def act_on_opportunity_preference(http_request: Request, proposal_id: str, request: OpportunityPreferenceActionRequest):
    authenticated_memory_context(http_request)
    from src.guardian.opportunity_preferences import apply_preference_action
    from src.work_board.repository import BoardError
    try:
        return await apply_preference_action(http_request.state.operator, proposal_id, request)
    except BoardError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": str(exc)}) from exc
    except CapabilityJournalError as exc:
        raise HTTPException(status_code=503, detail={"code": "source_baseline_integrity_unverifiable"}) from exc
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=409, detail={"code": "opportunity_preference_binding_unverifiable"}) from exc


@router.post("/memory/task-proposals/{proposal_id}/actions")
async def act_on_memory_task_proposal(
    http_request: Request,
    proposal_id: str,
    request: MemoryTaskProposalActionRequest,
):
    context = authenticated_memory_context(http_request)
    try:
        result = await apply_memory_proposal_action(
            owner_principal_id=context.actor,
            owner_session_id=context.session_id,
            proposal_id=proposal_id,
            action=request.action,
            expected_revision=request.expected_revision,
            expected_preview_text_digest=request.expected_preview_text_digest,
            expected_task_revision=request.expected_task_revision,
            expected_goal_revision=request.expected_goal_revision,
            edited_text=request.edited_text,
            decision_effect=request.decision_effect,
            preferred_capability_id=request.preferred_capability_id,
            corrects_memory_id=request.corrects_memory_id,
            reason=request.reason,
        )
        if result.get("error_code") == "accepted_binding_unavailable":
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "accepted_binding_unavailable",
                    "proposal": result,
                },
            )
        return result
    except CapabilityJournalError as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "accepted_binding_unavailable",
                "recovery": "Restore the workspace signing key, then reverify the source and review the proposal again.",
            },
        ) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail={"code": str(exc)}) from exc
    except ValueError as exc:
        code = str(exc)
        status = 422 if code in {
            "unknown_proposal_action",
            "edited_text_requires_edit_accept",
            "preview_digest_required",
            "memory_kind_invalid",
            "decision_effect_invalid",
            "preferred_capability_unregistered",
            "rollback_reason_invalid",
        } else 409
        raise HTTPException(status_code=status, detail={"code": code}) from exc


@router.get("/memory/task-decisions")
async def get_memory_task_decisions(
    http_request: Request,
    task_id: str | None = None,
):
    """Return content-free same-card decision mechanics for the cockpit."""

    context = authenticated_memory_context(http_request)
    return {
        "receipts": await list_work_board_decision_receipts(
            owner_principal_id=context.actor,
            owner_session_id=context.session_id,
            task_id=task_id,
        )
    }


@router.post("/memory/{memory_id}/pin")
async def pin_memory_item(memory_id: str, http_request: Request, request: MemoryPinRequest):
    try:
        context = authenticated_memory_context(http_request)
        await _require_memory_owner(memory_id, context.session_id)
        return await pin_memory(
            memory_id=memory_id,
            actor=context.actor,
            reason=request.reason,
            privacy_boundary=request.privacy_boundary,
        )
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/memory/{memory_id}/forget")
async def forget_memory_item(memory_id: str, http_request: Request, request: MemoryForgetRequest):
    try:
        context = authenticated_memory_context(http_request)
        await _require_memory_owner(memory_id, context.session_id)
        return await forget_memory(
            memory_id=memory_id,
            actor=context.actor,
            reason=request.reason,
            mode=request.mode,
            privacy_boundary=request.privacy_boundary,
        )
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/memory/{memory_id}/audit")
async def audit_memory_item(memory_id: str, http_request: Request, request: MemoryAuditRequest):
    try:
        context = authenticated_memory_context(http_request)
        await _require_memory_owner(memory_id, context.session_id)
        return await audit_memory(
            memory_id=memory_id,
            actor=context.actor,
            reason=request.reason,
        )
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/memory/audit")
async def get_memory_audit(
    http_request: Request,
    memory_id: str | None = None,
    limit: int = 20,
):
    context = authenticated_memory_context(http_request)
    if memory_id:
        await _require_memory_owner(memory_id, context.session_id)
    return await list_memory_audit_receipts(
        memory_id=memory_id,
        limit=limit,
        owner_session_id=context.session_id,
    )


def _recovery_request_context(
    http_request: Request,
    request: MemoryRecoveryRequest | MemoryRestoreRequest,
) -> AuthenticatedMemoryContext:
    return authenticated_memory_context(
        http_request,
        requested_owner_session_id=request.owner_session_id,
        requested_source_session_id=request.source_session_id,
        requested_source_role=request.source_role,
    )


@asynccontextmanager
async def _bound_recovery_runtime(
    http_request: Request,
    context: AuthenticatedMemoryContext,
):
    """Bind middleware-verified operator authority around the store call."""

    principal = http_request.state.operator.principal
    tokens = set_runtime_context(
        context.session_id,
        "off",
        trust_principal=principal,
    )
    try:
        yield
    finally:
        reset_runtime_context(tokens)


@router.post("/memory/recovery/export")
async def export_memory_recovery_route(http_request: Request, request: MemoryRecoveryRequest):
    try:
        context = _recovery_request_context(http_request, request)
        async with _bound_recovery_runtime(http_request, context):
            return await export_memory_recovery_control(
                actor=context.actor,
                owner_session_id=context.session_id,
                authenticated_session_id=context.session_id,
                source_role=context.source_role,
                limit=request.limit,
            )
    except HTTPException:
        raise
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail={"code": "memory_authority_forbidden", "reason": str(exc)}) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail={"code": "memory_recovery_unavailable", "reason": str(exc)}) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/memory/recovery/rebuild")
async def rebuild_memory_recovery_route(http_request: Request, request: MemoryRecoveryRequest):
    try:
        context = _recovery_request_context(http_request, request)
        async with _bound_recovery_runtime(http_request, context):
            return await rebuild_memory_recovery_control(
                actor=context.actor,
                owner_session_id=context.session_id,
                authenticated_session_id=context.session_id,
                source_role=context.source_role,
                limit=request.limit,
            )
    except HTTPException:
        raise
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail={"code": "memory_authority_forbidden", "reason": str(exc)}) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail={"code": "memory_recovery_unavailable", "reason": str(exc)}) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/memory/recovery/restore")
async def restore_memory_recovery_route(http_request: Request, request: MemoryRestoreRequest):
    try:
        context = _recovery_request_context(http_request, request)
        async with _bound_recovery_runtime(http_request, context):
            return await restore_memory_recovery_control(
                archive=request.archive,
                actor=context.actor,
                owner_session_id=context.session_id,
                authenticated_session_id=context.session_id,
                source_role=context.source_role,
            )
    except HTTPException:
        raise
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail={"code": "memory_authority_forbidden", "reason": str(exc)}) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail={"code": "memory_recovery_unavailable", "reason": str(exc)}) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/memory/recovery/status")
async def get_memory_recovery_status(http_request: Request, owner_session_id: str | None = None):
    try:
        context = authenticated_memory_context(
            http_request,
            requested_owner_session_id=owner_session_id,
        )
        async with _bound_recovery_runtime(http_request, context):
            return await memory_recovery_status(
                owner_session_id=context.session_id,
                authenticated_session_id=context.session_id,
                actor=context.actor,
                source_role=context.source_role,
            )
    except HTTPException:
        raise
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail={"code": "memory_authority_forbidden", "reason": str(exc)}) from exc


@router.get("/memory/dreaming/status")
async def get_memory_dreaming_status(http_request: Request):
    """Return the latest owner-scoped cross-source dreaming receipt."""
    context = authenticated_memory_context(http_request)
    from src.memory.dreaming import latest_dreaming_status

    return await latest_dreaming_status(owner_session_id=context.session_id)


@router.post("/memory/dreaming/run")
async def post_memory_dreaming_run(http_request: Request):
    """Trigger cross-source dreaming synthesis on demand for the authenticated operator."""
    context = authenticated_memory_context(http_request)
    from src.memory.dreaming import run_dreaming_synthesis

    result = await run_dreaming_synthesis(
        owner_session_id=context.session_id,
        trigger="operator_manual",
        force=True,
        root_principal=http_request.state.operator.principal,
    )
    if result.outcome == "blocked":
        raise HTTPException(
            status_code=409,
            detail={
                "code": result.reason or "dreaming_blocked",
                "outcome": result.outcome,
                "reason": result.reason,
            },
        )
    return result.to_dict()


class DreamingSuggestionDispositionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: str = Field(min_length=1, max_length=16)
    suggestion_digest: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-fA-F]{64}$")
    target_type: str | None = Field(default=None, max_length=32)
    objective: str | None = Field(default=None, max_length=500)
    rationale: str | None = Field(default=None, max_length=1000)


@router.post("/memory/dreaming/suggestions/{episode_id}/disposition")
async def post_memory_dreaming_suggestion_disposition(
    episode_id: str,
    http_request: Request,
    request: DreamingSuggestionDispositionRequest,
):
    """Promote one Dreaming capability suggestion to an inert draft or dismiss it."""
    context = authenticated_memory_context(http_request)
    from src.memory.dreaming import DreamingSuggestionAction
    from src.memory.dreaming_promotion import set_dreaming_suggestion_disposition

    try:
        action = DreamingSuggestionAction(request.action.strip().lower())
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": "suggestion_action_invalid"},
        ) from exc

    operator = http_request.state.operator
    tokens = set_runtime_context(
        context.session_id,
        "high_risk",
        trust_principal=bind_operator_principal(operator, context.session_id),
    )
    try:
        assert_runtime_not_revoked()
        return await set_dreaming_suggestion_disposition(
            owner_session_id=context.session_id,
            owner_principal_id=context.actor,
            episode_id=episode_id,
            suggestion_digest=request.suggestion_digest,
            action=action,
            expected_target_type=request.target_type,
            expected_objective=request.objective,
            expected_rationale=request.rationale,
        )
    except RuntimeRevokedError as exc:
        raise HTTPException(
            status_code=401,
            detail={"code": "session_revoked", "message": "Operator session was revoked."},
        ) from exc
    except PermissionError as exc:
        raise HTTPException(
            status_code=403,
            detail={"code": "memory_authority_forbidden", "reason": str(exc)},
        ) from exc
    except LookupError as exc:
        raise HTTPException(
            status_code=404,
            detail={"code": str(exc)},
        ) from exc
    except (ValueError, RuntimeError) as exc:
        code = str(exc)
        if code in {
            "suggestion_digest_mismatch",
            "suggestion_tampered",
            "suggestion_target_type_invalid",
            "suggestion_disposition_conflict",
        }:
            raise HTTPException(status_code=409, detail={"code": code}) from exc
        raise HTTPException(status_code=500, detail={"code": "suggestion_disposition_failed"}) from exc
    finally:
        reset_runtime_context(tokens)


class JudgmentRuleTransitionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: str = Field(min_length=1, max_length=32)
    expected_revision: int = Field(ge=1)
    expected_preview_digest: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-fA-F]{64}$")
    edited_rule_text: str | None = Field(default=None, max_length=500)
    reason: str | None = Field(default=None, max_length=200)


async def _verify_live_judgment_rule_operator(http_request: Request) -> str:
    """Verify the operator's session is live (not revoked/expired) and return verified identity ID."""
    from src.db.engine import get_session
    from src.memory.facts import _owner

    async with get_session() as db:
        return await _owner(db, http_request.state.operator)


@router.get("/memory/dreaming/judgment-rules")
async def get_judgment_rule_drafts_route(
    http_request: Request,
    status: str | None = Query(
        default=None,
        pattern="^(pending_review|accepted|rejected|reverted)$",
    ),
):
    """List owner-scoped nightly Drafted Judgment Rules (#1314)."""
    context = authenticated_memory_context(http_request)
    from src.memory.dreaming_promotion import JudgmentRuleStatus, list_judgment_rule_drafts

    operator = http_request.state.operator
    tokens = set_runtime_context(
        context.session_id,
        "high_risk",
        trust_principal=bind_operator_principal(operator, context.session_id),
    )
    try:
        assert_runtime_not_revoked()
        async with _fact_errors():
            owner_identity_id = await _verify_live_judgment_rule_operator(http_request)
        parsed_status = JudgmentRuleStatus(status) if status is not None else None
        drafts = await list_judgment_rule_drafts(
            owner_session_id=context.session_id,
            owner_principal_id=context.actor,
            owner_identity_id=owner_identity_id,
            status=parsed_status,
        )
        return {"drafts": drafts}
    except RuntimeRevokedError as exc:
        raise HTTPException(
            status_code=401,
            detail={"code": "session_revoked", "message": "Operator session was revoked."},
        ) from exc
    finally:
        reset_runtime_context(tokens)


@router.post("/memory/dreaming/judgment-rules/draft")
async def post_draft_judgment_rules_route(http_request: Request):
    """Run a deterministic sweep of explicit operator rejections/corrections into pending rule drafts."""
    context = authenticated_memory_context(http_request)
    from src.memory.dreaming_promotion import draft_nightly_judgment_rules

    operator = http_request.state.operator
    tokens = set_runtime_context(
        context.session_id,
        "high_risk",
        trust_principal=bind_operator_principal(operator, context.session_id),
    )
    try:
        assert_runtime_not_revoked()
        async with _fact_errors():
            owner_identity_id = await _verify_live_judgment_rule_operator(http_request)
        drafts = await draft_nightly_judgment_rules(
            owner_session_id=context.session_id,
            owner_principal_id=context.actor,
            owner_identity_id=owner_identity_id,
        )
        return {"drafts": drafts, "count": len(drafts)}
    except RuntimeRevokedError as exc:
        raise HTTPException(
            status_code=401,
            detail={"code": "session_revoked", "message": "Operator session was revoked."},
        ) from exc
    finally:
        reset_runtime_context(tokens)


@router.post("/memory/dreaming/judgment-rules/{draft_id}/transition")
async def post_judgment_rule_transition_route(
    draft_id: str,
    http_request: Request,
    request: JudgmentRuleTransitionRequest,
):
    """Apply an explicit Accept, Edit & Accept, Reject, or Revert transition on one judgment rule draft."""
    context = authenticated_memory_context(http_request)
    from src.memory.dreaming_promotion import (
        JudgmentRuleAction,
        JudgmentRuleError,
        transition_judgment_rule_draft,
    )

    try:
        action = JudgmentRuleAction(request.action.strip().lower())
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail={"code": "judgment_rule_action_unknown"},
        ) from exc

    operator = http_request.state.operator
    tokens = set_runtime_context(
        context.session_id,
        "high_risk",
        trust_principal=bind_operator_principal(operator, context.session_id),
    )
    try:
        assert_runtime_not_revoked()
        async with _fact_errors():
            owner_identity_id = await _verify_live_judgment_rule_operator(http_request)
        return await transition_judgment_rule_draft(
            owner_session_id=context.session_id,
            owner_principal_id=context.actor,
            owner_identity_id=owner_identity_id,
            draft_id=draft_id,
            action=action,
            expected_revision=request.expected_revision,
            expected_preview_digest=request.expected_preview_digest,
            edited_rule_text=request.edited_rule_text,
            reason=request.reason,
        )
    except RuntimeRevokedError as exc:
        raise HTTPException(
            status_code=401,
            detail={"code": "session_revoked", "message": "Operator session was revoked."},
        ) from exc
    except JudgmentRuleError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code}) from exc
    finally:
        reset_runtime_context(tokens)
