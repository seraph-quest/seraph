"""Governed external write chat tools (#1683, ADR-044).

Exposes three typed native tools for single-thread chat write governance:

* ``draft_external_action``: creates a local-only draft + canonical
  ``ActionApprovalCard`` bound to an exact SHA-256 ``payload_digest`` with zero
  external provider contact.
* ``list_pending_action_cards``: lists the signed-in operator session's pending
  and approved-unconsumed ``ActionApprovalCard`` records without leaking other
  sessions or raw secrets.
* ``execute_approved_action``: verifies exact ``approval_id`` +
  ``expected_payload_digest`` match, atomically consumes the approval once via
  ``ApprovalRepository.consume_exact_in_session``, executes once through the
  registered or default production write executor, and returns a readback receipt.
"""

from __future__ import annotations

import errno
import hashlib
import hmac
import json
import logging
import os
import re
import stat
import threading
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import timezone
from pathlib import Path
from typing import Any

from smolagents import tool  # type: ignore[import-untyped]
from sqlalchemy import text
from sqlmodel import col, select

from src.approval.grant_scopes import GrantScope, WriteRiskTier
from src.approval.repository import (
    CONNECTOR_SEND_TOOL,
    GOVERNED_WRITE_TOOL,
    approval_repository,
    fingerprint_tool_call,
)
from src.approval.runtime import get_current_session_id, get_current_trust_principal
from src.connectors.sdk import ConnectorRefused
from src.connectors.write_contract import (
    ActionApprovalCard,
    ConnectorWriteContract,
    GovernedWriteExecutionReceipt,
    WriteAdapterKind,
    build_action_approval_card,
    canonical_write_payload_digest,
    execute_existing_owner_write,
    execute_sdk_sender_write,
    get_write_contract,
)
from src.db import engine as db_engine
from src.db.models import ApprovalRequest, ConnectorConnection, ConnectorGrant, Session
from src.security.trust_contract import AuthorityGrant
from src.tools._personal_ops_auth import (
    ToolOutcomeStatus,
    assert_live_operator_session,
    clamp_int,
    require_operator_context,
    run_async,
)
from src.utils.clock import get_clock

_HEX_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_MAX_PAYLOAD_JSON_BYTES = 32 * 1024
_MAX_STAGED_DRAFTS_PER_OWNER = 64
_MAX_STAGED_DRAFTS_GLOBAL = 512
_DEFAULT_CARD_LIMIT = 10
_MIN_CARD_LIMIT = 1
_MAX_CARD_LIMIT = 25


@dataclass(frozen=True)
class StagedGovernedDraft:
    """Process-local staged payload bound to one persisted exact ApprovalRequest."""

    owner_principal_id: str
    operator_session_id: str
    approval_id: str
    job_id: str
    contract: ConnectorWriteContract
    card: ActionApprovalCard
    payload: Mapping[str, Any]
    idempotency_key: str


@dataclass(frozen=True)
class _ExistingOwnerOperatorAdapter:
    """Verified operator handle passed to existing migrated write owners."""

    principal: Any
    principal_id: str
    session_id: str


GovernedWriteExecutor = Callable[
    [StagedGovernedDraft],
    Awaitable[GovernedWriteExecutionReceipt],
]


_DIR_OPEN_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
_FILE_READ_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
    | getattr(os, "O_NONBLOCK", 0)
)
_FILE_CREATE_FLAGS = (
    os.O_WRONLY
    | os.O_CREAT
    | os.O_EXCL
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
_MAX_PERSISTED_DRAFT_BYTES = 256 * 1024


def _governed_draft_scope_digest(owner_principal_id: str, operator_session_id: str) -> str:
    canonical = json.dumps(
        [owner_principal_id.strip(), operator_session_id.strip()],
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()[:32]


def _governed_draft_file_name(approval_id: str) -> str:
    digest = hashlib.sha256(approval_id.strip().encode("utf-8")).hexdigest()[:32]
    return f"gd_{digest}.json"


def _open_governed_drafts_dir_fd(
    owner_principal_id: str,
    operator_session_id: str,
    *,
    create: bool,
) -> int | None:
    from config.settings import settings
    from src.workspace import canonical_workspace_root

    root = canonical_workspace_root(settings.workspace_dir)
    if create:
        try:
            root.mkdir(parents=True, exist_ok=True)
        except OSError:
            return None
    try:
        cur_fd = os.open(root, _DIR_OPEN_FLAGS)
    except OSError:
        return None
    scope_digest = _governed_draft_scope_digest(owner_principal_id, operator_session_id)
    for segment, mode in (("artifacts", 0o755), ("governed-drafts", 0o700), (scope_digest, 0o700)):
        next_fd = -1
        try:
            try:
                next_fd = os.open(segment, _DIR_OPEN_FLAGS, dir_fd=cur_fd)
            except FileNotFoundError:
                if not create:
                    return None
                try:
                    os.mkdir(segment, mode=mode, dir_fd=cur_fd)
                except FileExistsError:
                    pass
                next_fd = os.open(segment, _DIR_OPEN_FLAGS, dir_fd=cur_fd)
                if mode == 0o700:
                    try:
                        os.fchmod(next_fd, 0o700)
                    except OSError:
                        pass
            if not stat.S_ISDIR(os.fstat(next_fd).st_mode):
                os.close(next_fd)
                return None
        except OSError as exc:
            if next_fd >= 0:
                os.close(next_fd)
            if exc.errno in {errno.ELOOP, errno.ENOTDIR, getattr(errno, "EMLINK", -1)}:
                return None
            return None
        finally:
            os.close(cur_fd)
        cur_fd = next_fd
    return cur_fd


_logger = logging.getLogger(__name__)


def _payload_contains_secret_literal(payload: Mapping[str, Any]) -> bool:
    from src.evolution.engine import contains_secret_literal

    serialized = json.dumps(dict(payload), sort_keys=True, separators=(",", ":"))
    return contains_secret_literal(serialized)


def _persist_staged_draft(draft: StagedGovernedDraft) -> None:
    if _payload_contains_secret_literal(draft.payload):
        _logger.warning(
            "governed_draft_store: refused to persist staged draft containing secret literal (approval_id=%s)",
            draft.approval_id,
        )
        return
    dir_fd = _open_governed_drafts_dir_fd(
        draft.owner_principal_id,
        draft.operator_session_id,
        create=True,
    )
    if dir_fd is None:
        _logger.warning(
            "governed_draft_store: unable to open storage directory (approval_id=%s)",
            draft.approval_id,
        )
        return
    file_name = _governed_draft_file_name(draft.approval_id)
    existing = [name for name in os.listdir(dir_fd) if name.startswith("gd_") and name.endswith(".json")]
    if file_name not in existing and len(existing) >= _MAX_STAGED_DRAFTS_PER_OWNER:
        os.close(dir_fd)
        _logger.warning(
            "governed_draft_store: on-disk owner quota exceeded (approval_id=%s)",
            draft.approval_id,
        )
        return
    tmp_name = f".{file_name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    encoded = json.dumps(
        {
            "owner_principal_id": draft.owner_principal_id,
            "operator_session_id": draft.operator_session_id,
            "approval_id": draft.approval_id,
            "job_id": draft.job_id,
            "connector_id": draft.contract.connector_id,
            "action_kind": draft.contract.action_kind.value,
            "card": draft.card.model_dump(mode="json"),
            "payload": dict(draft.payload),
            "idempotency_key": draft.idempotency_key,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    try:
        if len(encoded) > _MAX_PERSISTED_DRAFT_BYTES:
            _logger.warning(
                "governed_draft_store: staged draft exceeded byte cap (approval_id=%s)",
                draft.approval_id,
            )
            return
        fd = os.open(tmp_name, _FILE_CREATE_FLAGS, 0o600, dir_fd=dir_fd)
        try:
            view = memoryview(encoded)
            written = 0
            while written < len(encoded):
                chunk = os.write(fd, view[written:])
                if chunk <= 0:
                    raise OSError("short write")
                written += chunk
            os.fsync(fd)
        except Exception as exc:
            os.close(fd)
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass
            _logger.warning(
                "governed_draft_store: failed writing staged draft (approval_id=%s, error=%s)",
                draft.approval_id,
                type(exc).__name__,
            )
            return
        os.close(fd)
        try:
            os.replace(tmp_name, file_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except OSError as exc:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass
            _logger.warning(
                "governed_draft_store: failed replacing staged draft (approval_id=%s, error=%s)",
                draft.approval_id,
                type(exc).__name__,
            )
    except OSError as exc:
        _logger.warning(
            "governed_draft_store: persistence error (approval_id=%s, error=%s)",
            draft.approval_id,
            type(exc).__name__,
        )
        return
    finally:
        os.close(dir_fd)


def _load_staged_draft(
    owner_principal_id: str,
    operator_session_id: str,
    approval_id: str,
) -> StagedGovernedDraft | None:
    dir_fd = _open_governed_drafts_dir_fd(
        owner_principal_id,
        operator_session_id,
        create=False,
    )
    if dir_fd is None:
        return None
    file_name = _governed_draft_file_name(approval_id)
    fd = -1
    try:
        fd = os.open(file_name, _FILE_READ_FLAGS, dir_fd=dir_fd)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_PERSISTED_DRAFT_BYTES:
            return None
        chunks = bytearray()
        while len(chunks) <= _MAX_PERSISTED_DRAFT_BYTES:
            block = os.read(fd, min(16_384, _MAX_PERSISTED_DRAFT_BYTES + 1 - len(chunks)))
            if not block:
                break
            chunks.extend(block)
        if len(chunks) > _MAX_PERSISTED_DRAFT_BYTES:
            return None
        raw = json.loads(bytes(chunks).decode("utf-8"))
        if not isinstance(raw, dict):
            return None
        if (
            raw.get("owner_principal_id") != owner_principal_id
            or raw.get("operator_session_id") != operator_session_id
            or raw.get("approval_id") != approval_id
        ):
            return None
        contract = get_write_contract(str(raw["connector_id"]), str(raw["action_kind"]))
        card = ActionApprovalCard.model_validate(raw["card"])
        payload = raw.get("payload")
        if not isinstance(payload, dict):
            return None
        return StagedGovernedDraft(
            owner_principal_id=owner_principal_id,
            operator_session_id=operator_session_id,
            approval_id=approval_id,
            job_id=str(raw["job_id"]),
            contract=contract,
            card=card,
            payload=payload,
            idempotency_key=str(raw.get("idempotency_key") or ""),
        )
    except (OSError, UnicodeDecodeError, ValueError, KeyError, ConnectorRefused):
        return None
    finally:
        if fd >= 0:
            os.close(fd)
        os.close(dir_fd)


def _unlink_staged_draft(
    owner_principal_id: str,
    operator_session_id: str,
    approval_id: str,
) -> None:
    dir_fd = _open_governed_drafts_dir_fd(
        owner_principal_id,
        operator_session_id,
        create=False,
    )
    if dir_fd is None:
        return
    try:
        os.unlink(_governed_draft_file_name(approval_id), dir_fd=dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


class GovernedDraftStore:
    """Thread-safe durable owner-scoped store for staged governed external write drafts.

    Persists staged payloads as ``0600`` owner-scoped JSON files via ``dir_fd`` +
    ``O_NOFOLLOW`` so pending/approved approval cards survive process restarts.
    Eviction is strictly scoped per owner so one operator can never evict
    another operator's pending draft.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_approval: dict[tuple[str, str, str], StagedGovernedDraft] = {}

    def put(self, draft: StagedGovernedDraft) -> None:
        key = (draft.owner_principal_id, draft.operator_session_id, draft.approval_id)
        with self._lock:
            if key not in self._by_approval:
                owner_keys = [k for k in self._by_approval if k[0] == draft.owner_principal_id]
                if len(owner_keys) < _MAX_STAGED_DRAFTS_PER_OWNER and len(self._by_approval) >= _MAX_STAGED_DRAFTS_GLOBAL:
                    raise ConnectorRefused("governed_draft_capacity_exceeded")
                while len(owner_keys) >= _MAX_STAGED_DRAFTS_PER_OWNER:
                    evicted = owner_keys.pop(0)
                    self._by_approval.pop(evicted, None)
                    _unlink_staged_draft(*evicted)
            self._by_approval[key] = draft
            _persist_staged_draft(draft)

    def get(
        self,
        owner_principal_id: str,
        operator_session_id: str,
        approval_id: str,
    ) -> StagedGovernedDraft | None:
        key = (owner_principal_id, operator_session_id, approval_id)
        with self._lock:
            cached = self._by_approval.get(key)
            if cached is not None:
                return cached
            loaded = _load_staged_draft(owner_principal_id, operator_session_id, approval_id)
            if loaded is not None:
                self._by_approval.setdefault(key, loaded)
            return loaded

    def pop(
        self,
        owner_principal_id: str,
        operator_session_id: str,
        approval_id: str,
    ) -> StagedGovernedDraft | None:
        key = (owner_principal_id, operator_session_id, approval_id)
        with self._lock:
            removed = self._by_approval.pop(key, None)
            if removed is None:
                removed = _load_staged_draft(owner_principal_id, operator_session_id, approval_id)
            _unlink_staged_draft(owner_principal_id, operator_session_id, approval_id)
            return removed

    def clear(self) -> None:
        with self._lock:
            keys = list(self._by_approval.keys())
            self._by_approval.clear()
            for owner_principal_id, operator_session_id, approval_id in keys:
                _unlink_staged_draft(owner_principal_id, operator_session_id, approval_id)


governed_draft_store = GovernedDraftStore()
_write_executor: GovernedWriteExecutor | None = None


def set_governed_write_executor(executor: GovernedWriteExecutor | None) -> None:
    """Install or clear a governed write execution override (for isolated tests)."""
    global _write_executor
    _write_executor = executor


def get_governed_write_executor() -> GovernedWriteExecutor | None:
    """Return the currently bound governed write executor override, if any."""
    return _write_executor


def reset_governed_write_state() -> None:
    """Reset the process-local staged draft store and executor override (test isolation)."""
    governed_draft_store.clear()
    set_governed_write_executor(None)


def _default_callback_redirect_uri() -> str:
    from config.settings import settings
    from src.api.connectors import CALLBACK_PATH

    origins = [
        item.strip().rstrip("/")
        for item in str(getattr(settings, "operator_auth_allowed_origins", "") or "").split(",")
        if item.strip()
    ]
    if not origins:
        raise ConnectorRefused("connector_endpoint_invalid")
    return origins[0] + CALLBACK_PATH


async def _resolve_sdk_connection_and_grant(
    owner_principal_id: str,
    connector_id: str,
    readback_capability_id: str,
    readback_selectors: Mapping[str, Any],
) -> tuple[ConnectorConnection, ConnectorGrant]:
    """Resolve the operator's active ready SDK connection and matching readback grant; fail closed."""
    from src.connectors.grants import within as selectors_within

    async with db_engine.get_session() as db:
        conns = (
            await db.execute(
                select(ConnectorConnection).where(
                    col(ConnectorConnection.owner_principal_id) == owner_principal_id,
                    col(ConnectorConnection.connector_id) == connector_id,
                    col(ConnectorConnection.state) == "ready",
                )
            )
        ).scalars().all()
        if not conns:
            raise ConnectorRefused("connector_connection_not_found")
        if len(conns) > 1:
            raise ConnectorRefused("connector_connection_ambiguous")
        conn = conns[0]

        grants = (
            await db.execute(
                select(ConnectorGrant).where(
                    col(ConnectorGrant.owner_principal_id) == owner_principal_id,
                    col(ConnectorGrant.connector_id) == connector_id,
                    col(ConnectorGrant.connection_id) == conn.connection_id,
                    col(ConnectorGrant.connection_revision) == conn.revision,
                    col(ConnectorGrant.capability_id) == readback_capability_id,
                    col(ConnectorGrant.state) == "active",
                )
            )
        ).scalars().all()
        matched_grant: ConnectorGrant | None = None
        for grant in grants:
            try:
                grant_selectors = json.loads(grant.selectors_json or "{}")
            except (TypeError, ValueError):
                continue
            if isinstance(grant_selectors, Mapping) and selectors_within(readback_selectors, grant_selectors):
                matched_grant = grant
                break
        if matched_grant is None:
            raise ConnectorRefused("connector_grant_not_found")
        db.expunge(conn)
        db.expunge(matched_grant)
        return conn, matched_grant


async def default_governed_write_executor(
    staged: StagedGovernedDraft,
) -> GovernedWriteExecutionReceipt:
    """Production executor dispatching approved writes to native SDK senders or existing owners."""
    contract = staged.contract
    if contract.adapter_kind is WriteAdapterKind.SDK_SENDER:
        from src.connectors.runtime import runtime_for
        from src.connectors.sdk import resolve_binding
        from src.connectors.sender import (
            DraftContext,
            DraftRequest,
            create_draft,
            payload_digest as sender_payload_digest,
        )
        from src.connectors.store import ConnectorOwner

        binding = resolve_binding(contract.connector_id, require_enabled=True)
        send_cap = binding.manifest.capability(contract.send_capability_id)
        draft_cap = binding.manifest.capability(contract.draft_capability_id)
        if send_cap is None or draft_cap is None:
            raise ConnectorRefused("connector_capability_unknown")

        runtime = runtime_for(contract.connector_id)
        provider = runtime.provider()
        transport = runtime.transport()
        endpoints = runtime.endpoints(_default_callback_redirect_uri())
        owner = ConnectorOwner(staged.owner_principal_id, staged.operator_session_id)

        preview_draft = await provider.draft(
            DraftContext(
                connector_id=contract.connector_id,
                capability_id=contract.draft_capability_id,
                send_capability_id=contract.send_capability_id,
                payload_fields=send_cap.payload_fields,
            ),
            DraftRequest(
                connection_id="preflight",
                capability_id=contract.draft_capability_id,
                grant_id="preflight",
                expected_connection_revision=1,
                expected_grant_revision=1,
                content=dict(staged.payload),
                request_key=f"gw:{staged.job_id[:64]}",
            ),
        )
        conn, grant = await _resolve_sdk_connection_and_grant(
            staged.owner_principal_id,
            contract.connector_id,
            contract.readback_capability_id,
            preview_draft.readback_selectors,
        )
        sdk_draft = await create_draft(
            owner,
            contract.connector_id,
            DraftRequest(
                connection_id=conn.connection_id,
                capability_id=contract.draft_capability_id,
                grant_id=grant.grant_id,
                expected_connection_revision=conn.revision,
                expected_grant_revision=grant.revision,
                content=dict(staged.payload),
                request_key=f"gw:{staged.job_id[:64]}",
            ),
            provider=provider,
        )
        expected_sdk_digest = sender_payload_digest(
            contract.connector_id,
            contract.send_capability_id,
            preview_draft.payload,
        )
        if not hmac.compare_digest(sdk_draft.payload_digest, expected_sdk_digest):
            raise ConnectorRefused("payload_digest_mismatch")
        resolved = await approval_repository.resolve(
            sdk_draft.approval_id,
            "approved",
            expected_payload_digest=sdk_draft.payload_digest,
        )
        if resolved is None or resolved.status != "approved":
            raise ConnectorRefused("connector_send_approval_required")
        return await execute_sdk_sender_write(
            owner=owner,
            contract=contract,
            job_id=sdk_draft.job_id,
            approval_id=staged.approval_id,
            payload_digest=staged.card.payload_digest,
            provider=provider,
            transport=transport,
            endpoints=endpoints,
            readback_key=f"rb-{staged.job_id[:48]}",
        )

    if contract.adapter_kind is WriteAdapterKind.EXISTING_OWNER:
        owner_job_id = str(staged.payload.get("owner_job_id") or staged.payload.get("job_id") or "").strip()
        if not owner_job_id:
            raise ConnectorRefused("connector_owner_job_required")
        principal = get_current_trust_principal()
        grants = {
            str(getattr(grant, "value", grant))
            for grant in (getattr(principal, "grants", ()) or ())
        }
        operator = _ExistingOwnerOperatorAdapter(
            principal=principal,
            principal_id=staged.owner_principal_id,
            session_id=staged.operator_session_id,
        )
        report_raw = staged.payload.get("report")
        owner_kwargs: dict[str, Any] = {
            "owner_principal_id": staged.owner_principal_id,
            "owner_session_id": staged.operator_session_id,
            "report": dict(report_raw) if isinstance(report_raw, Mapping) else {},
            # Never bypass the owner's own seam check from tool payload input.
            "seam_admitted": False,
            "external_mutation_granted": AuthorityGrant.EXTERNAL_MUTATION.value in grants,
            "expected_revision": staged.payload.get("expected_revision"),
            "fencing_token": staged.payload.get("fencing_token") or "",
        }
        return await execute_existing_owner_write(
            contract=contract,
            operator=operator,
            approval_id=staged.approval_id,
            job_id=owner_job_id,
            payload_digest=staged.card.payload_digest,
            owner_kwargs=owner_kwargs,
        )

    raise ConnectorRefused("connector_write_adapter_mismatch")


def _refused(reason: str, message: str, **extras: Any) -> str:
    payload: dict[str, Any] = {
        "status": ToolOutcomeStatus.REFUSED.value,
        "provider_contact": False,
        "reason": reason,
        "message": message,
        **extras,
    }
    return json.dumps(payload, ensure_ascii=False)


def _parse_payload_object(payload_json: str) -> tuple[dict[str, Any] | None, str | None]:
    raw = str(payload_json or "").strip()
    if not raw:
        return None, "payload_json must be a non-empty JSON object."
    encoded = raw.encode("utf-8")
    if len(encoded) > _MAX_PAYLOAD_JSON_BYTES:
        return None, f"payload_json exceeds the {_MAX_PAYLOAD_JSON_BYTES}-byte cap."
    if "\x00" in raw:
        return None, "payload_json must not contain null bytes."
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        return None, f"Invalid payload_json: {exc.msg}."
    if not isinstance(parsed, dict) or not parsed:
        return None, "payload_json must decode to a non-empty JSON object."
    return dict(parsed), None


def _stable_ids(
    principal_id: str,
    operator_session_id: str,
    connector_id: str,
    action_kind: str,
    idempotency_key: str,
) -> tuple[str, str]:
    seed = f"governed-write|{principal_id}|{operator_session_id}|{connector_id}|{action_kind}|{idempotency_key}"
    job_id = "governed-write:" + uuid.uuid5(uuid.NAMESPACE_URL, seed).hex
    approval_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{job_id}:exact-approval"))
    return job_id, approval_id


def _card_fingerprint(
    connector_id: str,
    action_kind: str,
    payload_digest: str,
    job_id: str,
    *,
    recipient_summary: str,
    subject_or_target: str,
) -> str:
    return fingerprint_tool_call(
        GOVERNED_WRITE_TOOL,
        {
            "connector_id": connector_id,
            "action_kind": action_kind,
            "payload_digest": payload_digest,
            "job_id": job_id,
            "recipient_summary": recipient_summary,
            "subject_or_target": subject_or_target,
        },
    )


async def draft_external_action_async(
    connector_id: str,
    action_kind: str,
    recipient_summary: str = "",
    subject_or_target: str = "",
    payload_json: str = "",
    idempotency_key: str = "",
) -> str:
    """Create a local-only external write draft and exact ``ActionApprovalCard`` (zero external contact)."""
    context = require_operator_context("draft_external_action")
    clean_connector = str(connector_id or "").strip()
    clean_action = str(action_kind or "").strip()
    clean_recipient = str(recipient_summary or "")
    clean_target = str(subject_or_target or "")

    try:
        contract = get_write_contract(clean_connector, clean_action)
    except ConnectorRefused as exc:
        return _refused(exc.code, f"Unsupported governed write contract ({clean_connector}/{clean_action}).")

    payload, payload_error = _parse_payload_object(payload_json)
    if payload is None:
        return _refused("invalid_payload", payload_error or "Invalid payload_json.")

    clean_key = str(idempotency_key or "").strip()
    if clean_key:
        if not _IDEMPOTENCY_KEY_RE.fullmatch(clean_key):
            return _refused("invalid_idempotency_key", "idempotency_key contains disallowed characters.")
    else:
        clean_key = f"draft-{uuid.uuid4().hex}"

    job_id, approval_id = _stable_ids(
        context.principal_id,
        context.operator_session_id,
        contract.connector_id,
        contract.action_kind.value,
        clean_key,
    )
    try:
        card = build_action_approval_card(
            contract=contract,
            recipient_summary=clean_recipient,
            subject_or_target=clean_target,
            payload=payload,
            approval_id=approval_id,
            job_id=job_id,
        )
    except ConnectorRefused as exc:
        return _refused(exc.code, f"Governed write draft refused fail-closed: {exc.code}.")

    digest = card.payload_digest
    fp = _card_fingerprint(
        contract.connector_id,
        contract.action_kind.value,
        digest,
        job_id,
        recipient_summary=card.recipient_summary,
        subject_or_target=card.subject_or_target,
    )
    now = get_clock().now(timezone.utc)

    async with db_engine.get_session() as db:
        if db.get_bind().dialect.name == "sqlite":
            await db.execute(text("BEGIN IMMEDIATE"))
        await assert_live_operator_session(db, context, "draft_external_action")
        existing = await db.get(ApprovalRequest, approval_id)
        if existing is not None:
            if (
                existing.owner_principal_id != context.principal_id
                or existing.operator_session_id != context.operator_session_id
                or existing.fingerprint != fp
            ):
                return _refused(
                    "draft_idempotency_conflict",
                    "An existing draft with this idempotency_key has a different payload or owner.",
                )
            if existing.status in {"pending", "approved"}:
                staged = StagedGovernedDraft(
                    owner_principal_id=context.principal_id,
                    operator_session_id=context.operator_session_id,
                    approval_id=approval_id,
                    job_id=job_id,
                    contract=contract,
                    card=card,
                    payload=payload,
                    idempotency_key=clean_key,
                )
                try:
                    governed_draft_store.put(staged)
                except ConnectorRefused as exc:
                    return _refused(exc.code, "Staged draft capacity reached; resolve existing drafts first.")
            else:
                governed_draft_store.pop(context.principal_id, context.operator_session_id, approval_id)
            return json.dumps(
                {
                    "status": ToolOutcomeStatus.OK.value,
                    "provider_contact": False,
                    "replayed": True,
                    "approval_status": existing.status,
                    "action_approval_card": card.model_dump(mode="json"),
                },
                ensure_ascii=False,
            )

        details = {
            "action_approval_card": card.model_dump(mode="json"),
            "card_id": card.card_id,
            "connector_id": contract.connector_id,
            "action_kind": contract.action_kind.value,
            "risk_tier": WriteRiskTier.EXTERNAL_MUTATION.value,
            "grant_scope": GrantScope.EXACT_PAYLOAD_ONCE.value,
            "payload_digest": digest,
            "durable_job_id": job_id,
            "approval_id": approval_id,
            "readback_supported": contract.readback_supported,
            "reversible": contract.reversible,
            "attachment_refs": [],
        }
        chat_session_id = str(get_current_session_id() or "").strip() or context.operator_session_id
        existing_session = await db.get(Session, chat_session_id)
        if existing_session is None:
            db.add(Session(id=chat_session_id, owner_principal_id=context.principal_id))
            await db.flush()
        elif existing_session.owner_principal_id is None:
            if chat_session_id == context.operator_session_id:
                existing_session.owner_principal_id = context.principal_id
                await db.flush()
            else:
                return _refused(
                    "session_owner_unbound",
                    "Chat session is not bound to the authenticated operator.",
                )
        elif existing_session.owner_principal_id != context.principal_id:
            return _refused(
                "session_owner_mismatch",
                "Chat session belongs to a different operator.",
            )
        staged_draft = StagedGovernedDraft(
            owner_principal_id=context.principal_id,
            operator_session_id=context.operator_session_id,
            approval_id=approval_id,
            job_id=job_id,
            contract=contract,
            card=card,
            payload=payload,
            idempotency_key=clean_key,
        )
        try:
            governed_draft_store.put(staged_draft)
        except ConnectorRefused as exc:
            return _refused(exc.code, "Staged draft capacity reached; resolve existing drafts first.")
        db.add(
            ApprovalRequest(
                id=approval_id,
                session_id=chat_session_id,
                conversation_id=chat_session_id,
                thread_id=chat_session_id,
                owner_principal_id=context.principal_id,
                operator_session_id=context.operator_session_id,
                channel="web",
                transport="chat_tool",
                correlation_id=f"governed-write:{job_id}",
                attachment_refs_json="[]",
                action="send",
                expires_at=None,
                tool_name=GOVERNED_WRITE_TOOL,
                risk_level="high",
                status="pending",
                fingerprint=fp,
                summary=f"Approve exact {contract.connector_id} write ({contract.action_kind.value}) to {card.recipient_summary}?",
                details_json=json.dumps(details, sort_keys=True),
                created_at=now,
            )
        )

    return json.dumps(
        {
            "status": ToolOutcomeStatus.OK.value,
            "provider_contact": False,
            "replayed": False,
            "approval_status": "pending",
            "action_approval_card": card.model_dump(mode="json"),
        },
        ensure_ascii=False,
    )


async def list_pending_action_cards_async(limit: int = _DEFAULT_CARD_LIMIT) -> str:
    """List pending and approved-unconsumed ``ActionApprovalCard`` rows for the active session."""
    context = require_operator_context("list_pending_action_cards")
    clamped = clamp_int(
        limit,
        default=_DEFAULT_CARD_LIMIT,
        minimum=_MIN_CARD_LIMIT,
        maximum=_MAX_CARD_LIMIT,
    )
    async with db_engine.get_session() as db:
        await assert_live_operator_session(db, context, "list_pending_action_cards")
        rows = (
            await db.execute(
                select(ApprovalRequest)
                .where(
                    col(ApprovalRequest.owner_principal_id) == context.principal_id,
                    col(ApprovalRequest.operator_session_id) == context.operator_session_id,
                    col(ApprovalRequest.tool_name).in_((GOVERNED_WRITE_TOOL, CONNECTOR_SEND_TOOL)),
                    col(ApprovalRequest.status).in_(("pending", "approved")),
                )
                .order_by(col(ApprovalRequest.created_at).desc())
                .limit(clamped)
            )
        ).scalars().all()

    cards: list[dict[str, Any]] = []
    for row in rows:
        try:
            details = json.loads(row.details_json or "{}")
        except (TypeError, ValueError):
            details = {}
        if not isinstance(details, dict):
            details = {}
        embedded_card = details.get("action_approval_card")
        if isinstance(embedded_card, dict):
            cards.append({**embedded_card, "approval_status": row.status})
        else:
            cards.append(
                {
                    "card_id": str(details.get("card_id") or f"card:{row.id}"),
                    "connector_id": str(details.get("connector_id") or "unknown"),
                    "action_kind": str(details.get("action_kind") or details.get("capability_id") or row.tool_name),
                    "risk_tier": str(details.get("risk_tier") or WriteRiskTier.EXTERNAL_MUTATION.value),
                    "grant_scope": str(details.get("grant_scope") or GrantScope.EXACT_PAYLOAD_ONCE.value),
                    "recipient_summary": str(details.get("recipient_summary") or row.summary),
                    "subject_or_target": str(details.get("subject_or_target") or details.get("capability_id") or ""),
                    "payload_preview": str(details.get("payload_preview") or row.summary),
                    "payload_digest": str(details.get("payload_digest") or ""),
                    "approval_id": row.id,
                    "job_id": str(details.get("durable_job_id") or ""),
                    "readback_supported": bool(details.get("readback_supported", True)),
                    "reversible": bool(details.get("reversible", False)),
                    "approval_status": row.status,
                }
            )
    return json.dumps(
        {
            "status": ToolOutcomeStatus.OK.value if cards else ToolOutcomeStatus.EMPTY.value,
            "provider_contact": False,
            "count": len(cards),
            "cards": cards,
        },
        ensure_ascii=False,
    )


async def execute_approved_action_async(
    approval_id: str,
    expected_payload_digest: str,
) -> str:
    """Consume an exact approved ``ActionApprovalCard`` once and execute with readback receipt."""
    context = require_operator_context("execute_approved_action")
    clean_approval_id = str(approval_id or "").strip()
    clean_digest = str(expected_payload_digest or "").strip()
    if not clean_approval_id:
        return _refused("approval_id_required", "approval_id is required.")
    if not _HEX_SHA256_RE.fullmatch(clean_digest):
        return _refused(
            "payload_digest_invalid",
            "expected_payload_digest must be a 64-character lowercase SHA-256 hex digest.",
        )

    executor = get_governed_write_executor() or default_governed_write_executor

    async with db_engine.get_session() as db:
        if db.get_bind().dialect.name == "sqlite":
            await db.execute(text("BEGIN IMMEDIATE"))
        await assert_live_operator_session(db, context, "execute_approved_action")
        row = await db.get(ApprovalRequest, clean_approval_id)
        if (
            row is None
            or row.tool_name != GOVERNED_WRITE_TOOL
            or row.owner_principal_id != context.principal_id
            or row.operator_session_id != context.operator_session_id
        ):
            return _refused("approval_not_found", "No matching governed write approval found for this session.")
        if row.status == "pending":
            return _refused("approval_not_granted", "Operator approval is still pending.")
        if row.status == "consumed":
            return _refused("approval_already_consumed", "This exact approval has already been consumed.")
        if row.status != "approved":
            return _refused("approval_not_approved", f"Approval is in non-executable state: {row.status}.")

        try:
            details = json.loads(row.details_json or "{}")
        except (TypeError, ValueError):
            return _refused("approval_details_corrupt", "Stored approval details are unreadable.")
        bound_digest = details.get("payload_digest") if isinstance(details, dict) else None
        if not isinstance(bound_digest, str) or not hmac.compare_digest(bound_digest, clean_digest):
            return _refused(
                "payload_digest_mismatch",
                "expected_payload_digest does not match the approved payload digest; refusing fail-closed.",
            )

        staged = governed_draft_store.get(
            context.principal_id,
            context.operator_session_id,
            clean_approval_id,
        )
        if staged is None:
            return _refused(
                "draft_unavailable",
                "Staged local draft is unavailable in durable storage; re-draft and re-approve.",
            )
        recomputed = canonical_write_payload_digest(
            staged.contract.connector_id,
            staged.contract.action_kind,
            staged.payload,
            recipient_summary=staged.card.recipient_summary,
            subject_or_target=staged.card.subject_or_target,
        )
        if not hmac.compare_digest(recomputed, clean_digest):
            return _refused(
                "payload_digest_mismatch",
                "Staged payload digest diverged from approved digest; refusing fail-closed.",
            )
        expected_fp = _card_fingerprint(
            staged.contract.connector_id,
            staged.contract.action_kind.value,
            clean_digest,
            staged.job_id,
            recipient_summary=staged.card.recipient_summary,
            subject_or_target=staged.card.subject_or_target,
        )
        if not hmac.compare_digest(row.fingerprint, expected_fp):
            return _refused("approval_fingerprint_mismatch", "Approval fingerprint mismatch; refusing fail-closed.")

        consumed = await approval_repository.consume_exact_in_session(
            db,
            clean_approval_id,
            tool_name=GOVERNED_WRITE_TOOL,
            fingerprint=expected_fp,
            owner_principal_id=context.principal_id,
            operator_session_id=context.operator_session_id,
        )
        if not consumed:
            return _refused("approval_consume_failed", "Approval could not be consumed atomically.")

    # Pop staged draft after atomic consumption so it cannot be re-executed.
    governed_draft_store.pop(context.principal_id, context.operator_session_id, clean_approval_id)

    try:
        receipt = await executor(staged)
    except ConnectorRefused as exc:
        return json.dumps(
            {
                "status": ToolOutcomeStatus.REFUSED.value,
                "reason": exc.code,
                "approval_id": clean_approval_id,
                "job_id": staged.job_id,
                "payload_digest": clean_digest,
                "message": f"Governed write refused during execution: {exc.code}",
            },
            ensure_ascii=False,
        )

    return json.dumps(
        {
            "status": ToolOutcomeStatus.OK.value,
            "card_id": staged.card.card_id,
            "receipt": receipt.model_dump(mode="json"),
        },
        ensure_ascii=False,
    )


@tool
def draft_external_action(
    connector_id: str,
    action_kind: str,
    recipient_summary: str = "",
    subject_or_target: str = "",
    payload_json: str = "",
    idempotency_key: str = "",
) -> str:
    """Create a local-only draft and exact ActionApprovalCard for an external write without contacting any provider.

    Args:
        connector_id: Target connector id (slack, m365, gmail, google_calendar, github, forgejo).
        action_kind: Canonical ConnectorWriteActionKind value (for example slack.message.post or m365.mail.send).
        recipient_summary: Optional recipient or channel summary (auto-derived from payload; refused if mismatched).
        subject_or_target: Optional subject line, thread, or resource target (auto-derived from payload; refused if mismatched).
        payload_json: JSON object containing the exact payload fields to bind by SHA-256 digest.
        idempotency_key: Optional caller-supplied idempotency key for safe draft replay.
    """
    return run_async(
        draft_external_action_async(
            connector_id=str(connector_id or ""),
            action_kind=str(action_kind or ""),
            recipient_summary=str(recipient_summary or ""),
            subject_or_target=str(subject_or_target or ""),
            payload_json=str(payload_json or ""),
            idempotency_key=str(idempotency_key or ""),
        )
    )


@tool
def list_pending_action_cards(limit: int = _DEFAULT_CARD_LIMIT) -> str:
    """List pending and approved-unconsumed ActionApprovalCard items for the current operator session.

    Args:
        limit: Maximum number of cards to return (clamped to 1-25, default 10).
    """
    return run_async(list_pending_action_cards_async(limit=limit))


@tool
def execute_approved_action(approval_id: str, expected_payload_digest: str) -> str:
    """Consume an exact operator-approved ActionApprovalCard once and execute the bound external write.

    Args:
        approval_id: Identifier of the approved ActionApprovalCard approval request.
        expected_payload_digest: Exact 64-character SHA-256 payload digest shown to the operator.
    """
    return run_async(
        execute_approved_action_async(
            approval_id=str(approval_id or ""),
            expected_payload_digest=str(expected_payload_digest or ""),
        )
    )


__all__ = [
    "GovernedDraftStore",
    "GovernedWriteExecutor",
    "StagedGovernedDraft",
    "default_governed_write_executor",
    "draft_external_action",
    "draft_external_action_async",
    "execute_approved_action",
    "execute_approved_action_async",
    "get_governed_write_executor",
    "governed_draft_store",
    "list_pending_action_cards",
    "list_pending_action_cards_async",
    "reset_governed_write_state",
    "set_governed_write_executor",
]
