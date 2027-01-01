"""Non-browser, exact-purpose pairing authority for the private Coach client."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import hashlib
import hmac
import json
import re
from uuid import uuid4

from sqlalchemy import select, text
from sqlmodel import col

from src.auth.service import AuthenticatedOperator, AuthFailure, _operator_for_record, _ownership_metadata
from src.auth.tailscale_transport import is_tailscale_https_transport
from src.db.engine import get_session
from src.db.models import AuditEvent, OperatorIdentity, OperatorSession, Secret
from src.extensions.node_pairing import NodePairingPolicy, PairingLifecycleState
from src.extensions.paired_edge import canonical_edge_scope, create_pairing, current_pairing, resolve_pairing_secret
from src.extensions.state import (
    extension_state_entry,
    load_extension_state_payload,
    revoke_node_adapter_pairing_entry,
    save_extension_state_payload,
)
from src.vault.repository import secret_binding_digest

_EXTENSION = "seraph.coach-phone"
_SCOPE = "coach.use"
_PURPOSE = "coach_private"
_POLICY = NodePairingPolicy(allowed_capabilities=(_SCOPE,), allowed_data_purposes=(_PURPOSE,))
_PAIR_ID = re.compile(r"pairing-[0-9a-f]{32}")
_ITEM = r"[A-Za-z0-9_.:-]{1,128}"
# The closed set of Coach routes a phone pairing may call (#1478): exactly the
# requests the iPhone client makes, as (method, mounted route template). Every
# other route, including the rest of /api/coach, refuses a phone pairing before
# authentication. Path parameters match one opaque journal identifier.
COACH_PHONE_ROUTES: tuple[tuple[str, str], ...] = (
    ("GET", "/api/coach/conversation/status"),
    ("POST", "/api/coach/conversation/turns"),
    ("POST", "/api/coach/conversation/proposals/{proposal_id}/confirm"),
    ("GET", "/api/coach/journal/records"),
    ("POST", "/api/coach/journal/records/{item_key}/keep"),
    ("POST", "/api/coach/journal/records/{item_key}/discard"),
    ("POST", "/api/coach/journal/search"),
    ("GET", "/api/coach/journal/threads"),
    ("GET", "/api/coach/journal/threads/{thread_id}"),
    ("GET", "/api/coach/journal/activity"),
    ("POST", "/api/coach/journal/activity"),
    ("GET", "/api/coach/journal/rhythm"),
    ("GET", "/api/coach/journal/checkins/morning/focus"),
    ("GET", "/api/coach/journal/checkins/{kind}/answer"),
    ("POST", "/api/coach/journal/checkins/{kind}/answer"),
)
# Closed set of unified Seraph + Voice HTTP routes reachable by a paired iPhone
# over Tailscale HTTPS without a browser cookie (#1624).
MOBILE_SERAPH_ROUTES: tuple[tuple[str, str], ...] = (
    ("GET", "/api/voice/status"),
    ("POST", "/api/voice/stt"),
    ("POST", "/api/voice/tts"),
    ("GET", "/api/sessions"),
    ("GET", "/api/sessions/search"),
    ("GET", "/api/sessions/{session_id}/messages"),
)
# Closed set of scoped approval and 2FA/CAPTCHA handoff routes reachable by a
# paired iPhone over Tailscale HTTPS (#1836). Never grants full operator
# sessions, vault access, settings mutations, or SESSION_LOW_RISK activation.
MOBILE_APPROVAL_HANDOFF_ROUTES: tuple[tuple[str, str], ...] = (
    ("GET", "/api/approvals/pending"),
    ("POST", "/api/approvals/{approval_id}/decide"),
    ("GET", "/api/browser/dedicated-profile/handoffs"),
    ("POST", "/api/browser/dedicated-profile/handoffs/{handoff_id}/resolve"),
)
PHONE_ALLOWED_ROUTES: tuple[tuple[str, str], ...] = (
    COACH_PHONE_ROUTES + MOBILE_SERAPH_ROUTES + MOBILE_APPROVAL_HANDOFF_ROUTES
)
PHONE_WS_ROUTES: frozenset[str] = frozenset({"/ws/chat", "/ws/voice"})
_PARAMETER = {"kind": "(?:morning|evening)"}


def _route_pattern(template: str) -> re.Pattern[str]:
    parts = re.split(r"\{([a-z_]+)\}", template)
    pattern = "".join(
        re.escape(part) if index % 2 == 0 else _PARAMETER.get(part, _ITEM)
        for index, part in enumerate(parts)
    )
    return re.compile(pattern)


_ROUTE_PATTERNS = tuple((method, _route_pattern(template)) for method, template in PHONE_ALLOWED_ROUTES)


def coach_phone_route_allowed(method: str, path: str) -> bool:
    if any(seg in {".", ".."} for seg in path.split("/")):
        return False
    return any(
        method == allowed and pattern.fullmatch(path) is not None
        for allowed, pattern in _ROUTE_PATTERNS
    )


def coach_phone_ws_route_allowed(path: str) -> bool:
    return path in PHONE_WS_ROUTES


def is_coach_phone_transport(*, scheme: str, host: str, peer: str | None) -> bool:
    return is_tailscale_https_transport(scheme=scheme, host=host, peer=peer)


def is_coach_phone_ws_transport(*, scheme: str, host: str, peer: str | None) -> bool:
    return scheme == "wss" and is_tailscale_https_transport(scheme="https", host=host, peer=peer)


@dataclass(frozen=True)
class CoachPhoneProof:
    pairing_id: str
    generation: int
    credential_ref: str
    vault_binding: str


@dataclass(frozen=True)
class CoachPhoneOperator(AuthenticatedOperator):
    """A revalidation ticket accepted by Coach only, never a browser session.

    A phone pairing is independent of any browser login (#1478). It ends only
    when the operator revokes it in the Devices list, the operator identity is
    revoked or gone, the configured sign-in secret changes, or a workspace
    restore invalidates its vault credential. Signing out of the cockpit, or a
    cockpit login expiring, never ends it.
    """

    _phone_proof: CoachPhoneProof | None = field(default=None, repr=False, compare=False)


def _sign_in_secret_digest() -> str:
    """Keyed digest of the configured sign-in secret, so a pairing ends when it changes.

    Keyed by a server key derived from the vault key, never stored in plain
    text, and compared only for equality. No time enters it.
    """
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    from config.settings import settings
    from src.vault.crypto import vault_key_material

    if settings.operator_auth_secret:
        configured = "secret:" + settings.operator_auth_secret
    elif settings.operator_auth_secret_hash:
        configured = "hash:" + settings.operator_auth_secret_hash
    else:
        configured = "none:"
    try:
        material = vault_key_material()
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise AuthFailure("coach_phone_pairing_invalid") from exc
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None,
               info=b"seraph.coach-phone.sign-in-secret.v1").derive(material)
    return hmac.new(key, configured.encode(), hashlib.sha256).hexdigest()


def _require_sign_in_unchanged(entry: dict) -> None:
    stored = entry.get("owner_sign_in_digest")
    if not isinstance(stored, str) or not stored:
        raise AuthFailure("coach_phone_pairing_invalid")
    if not hmac.compare_digest(stored, _sign_in_secret_digest()):
        raise AuthFailure("coach_phone_sign_in_changed")


async def _owner(db, entry: dict) -> AuthenticatedOperator:
    """The pairing's owner: its live operator identity, whatever its browser login is doing.

    The pairing acts as the principal of the login that created it, so its
    vault credential and journal stay with that owner. That login's sign-out
    (``revoked_at``) and idle or absolute expiry are never read here.
    """
    principal_id = entry.get("owner_principal_id")
    identity_id = entry.get("owner_identity_id")
    if not isinstance(principal_id, str) or not principal_id or not isinstance(identity_id, str) or not identity_id:
        raise AuthFailure("coach_phone_pairing_invalid")
    record = await db.scalar(select(OperatorSession).where(
        col(OperatorSession.principal_id) == principal_id,
        col(OperatorSession.is_bearer_tombstone).is_(False),
    ).execution_options(populate_existing=True))
    identity = await db.get(OperatorIdentity, identity_id, populate_existing=True)
    if record is None or record.operator_identity_id != identity_id or identity is None or identity.revoked_at is not None:
        raise AuthFailure("coach_phone_owner_revoked")
    continuity, recovery = await _ownership_metadata(db, record)
    if continuity != "stable":
        raise AuthFailure("coach_phone_pairing_invalid")
    return _operator_for_record(record, ownership_continuity=continuity, ownership_recovery_action=recovery)


def _locator(pairing_id: str) -> dict[str, str]:
    if not isinstance(pairing_id, str) or not _PAIR_ID.fullmatch(pairing_id):
        raise AuthFailure("coach_phone_pairing_invalid")
    return {"extension_id": _EXTENSION, "reference": f"coach-phone/{pairing_id}", "name": pairing_id}


def _current(payload: dict, pairing_id: str):
    locator = _locator(pairing_id)
    entry, state = current_pairing(payload, **locator)
    if state.lifecycle is PairingLifecycleState.REVOKED:
        raise AuthFailure("coach_phone_pairing_revoked")
    if (
        state.pairing_id != pairing_id
        or state.lifecycle is not PairingLifecycleState.PAIRED
        or entry.get("credential_owner_scope_version") != "owner-v1"
        or entry.get("credential_scope") != canonical_edge_scope(
            device_id=state.device_id, pairing_id=pairing_id, capability_scope=_SCOPE, data_purpose=_PURPOSE,
        )
        or not entry.get("credential_ref")
    ):
        raise AuthFailure("coach_phone_pairing_invalid")
    return entry, state


async def authenticate_coach_phone(pairing_id: str, credential: str) -> CoachPhoneOperator:
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", credential or ""):
        raise AuthFailure("coach_phone_pairing_invalid")
    entry, state = _current(load_extension_state_payload(), pairing_id)
    locator = _locator(pairing_id)
    try:
        # A workspace restore that invalidated the vault credential fails here first.
        secret = await resolve_pairing_secret(
            entry, state, extension_id=locator["extension_id"], reference=locator["reference"],
            presented_credential=credential,
        )
    except (ValueError, KeyError) as exc:
        raise AuthFailure("coach_phone_pairing_invalid") from exc
    _require_sign_in_unchanged(entry)
    async with get_session() as db:
        current = await _owner(db, entry)
    # The phone acts with its owner's own grants. Its scope is the closed route
    # list (checked before authentication) and the pairing recheck inside every
    # Coach journal writer and every step of a phone Coach turn.
    return CoachPhoneOperator(
        session_id=current.session_id,
        principal=current.principal,
        idle_expires_at=current.idle_expires_at,
        absolute_expires_at=current.absolute_expires_at,
        operator_identity_id=current.operator_identity_id,
        _phone_proof=CoachPhoneProof(pairing_id, state.generation, entry["credential_ref"], secret.binding_digest),
    )


async def _recheck(db, proof: CoachPhoneProof, *, principal_id: str, session_id: str | None) -> AuthenticatedOperator:
    """The exact pairing generation, its vault credential, sign-in secret and owner are all current."""
    entry, state = _current(load_extension_state_payload(), proof.pairing_id)
    if (
        state.generation != proof.generation
        or entry["credential_ref"] != proof.credential_ref
        or entry.get("owner_principal_id") != principal_id
    ):
        raise AuthFailure("coach_phone_pairing_revoked")
    vault_entry = await db.scalar(select(Secret).where(
        col(Secret.key) == entry.get("credential_vault_key"),
        col(Secret.owner_principal_id) == principal_id,
        col(Secret.revoked_at).is_(None),
    ).execution_options(populate_existing=True))
    if vault_entry is None or secret_binding_digest(vault_entry) != proof.vault_binding:
        raise AuthFailure("coach_phone_pairing_revoked")
    _require_sign_in_unchanged(entry)
    current = await _owner(db, entry)
    if (session_id is not None and current.session_id != session_id) or current.principal.principal_id != principal_id:
        raise AuthFailure("coach_phone_owner_revoked")
    return current


async def require_current_coach_phone_owner(db, operator: CoachPhoneOperator) -> AuthenticatedOperator:
    """Recheck a phone operator in place of a browser Root check; returns its current owner."""
    proof = operator._phone_proof
    if proof is None:
        raise AuthFailure("coach_phone_pairing_invalid")
    current = await _recheck(db, proof, principal_id=operator.principal.principal_id, session_id=operator.session_id)
    if not current.operator_identity_id or current.operator_identity_id != operator.operator_identity_id:
        raise AuthFailure("coach_phone_owner_revoked")
    return current


async def require_current_coach_phone_identity(db, operator: CoachPhoneOperator) -> str:
    """Recheck the exact pairing generation and owner while holding the Coach writer."""
    current = await require_current_coach_phone_owner(db, operator)
    return str(current.operator_identity_id)


def coach_phone_authority(operator) -> dict:
    """The phone proof a job's declared authority carries (covered by its authority digest).

    Only a ``CoachPhoneOperator`` that authenticated with a pairing has one; a
    browser or WebSocket operator never does.
    """
    proof = getattr(operator, "_phone_proof", None) if isinstance(operator, CoachPhoneOperator) else None
    if proof is None:
        return {}
    # ``pairing_ref`` is the pairing's vault reference (a digest, never the credential).
    # The key avoids the durable-job redaction of "credential"-named fields, which
    # would otherwise store a placeholder that no recheck could match.
    return {"coach_phone": {"pairing_id": proof.pairing_id, "generation": proof.generation,
                            "pairing_ref": proof.credential_ref, "vault_binding": proof.vault_binding}}


async def current_coach_phone_authority(
    db, authority: dict, *, principal_id: str, session_id: str | None,
) -> AuthenticatedOperator:
    """Recheck the phone proof a job's declared authority carries, in place of its login checks.

    ``session_id`` is the job's operator root when it records one; a phone
    turn's inference job records only its principal, which names that root.
    """
    raw = authority.get("coach_phone")
    if (
        not isinstance(raw, dict)
        or set(raw) != {"pairing_id", "generation", "pairing_ref", "vault_binding"}
        or type(raw["generation"]) is not int
        or not all(isinstance(raw[key], str) and raw[key] for key in ("pairing_id", "pairing_ref", "vault_binding"))
        or authority.get("principal") != principal_id
        or (session_id is not None and authority.get("session_id") != session_id)
    ):
        raise AuthFailure("coach_phone_pairing_invalid")
    proof = CoachPhoneProof(raw["pairing_id"], raw["generation"], raw["pairing_ref"], raw["vault_binding"])
    return await _recheck(db, proof, principal_id=principal_id, session_id=session_id)


# The proof of the phone Coach turn whose model step is running, for the
# inference job that model call admits (#1478). Set only from a
# ``CoachPhoneOperator`` by the Coach model step; read where that job is admitted.
_INFERENCE_PROOF: ContextVar[dict | None] = ContextVar("coach_phone_inference_proof", default=None)


@contextmanager
def coach_phone_inference(operator):
    """Bind a phone turn's proof to the model call made inside this block."""
    proof = coach_phone_authority(operator)
    token = _INFERENCE_PROOF.set(
        {"principal": operator.principal.principal_id, **proof} if proof else None)
    try:
        yield
    finally:
        _INFERENCE_PROOF.reset(token)


def coach_phone_inference_authority(owner_id: str) -> dict:
    """The phone proof for an inference job admitted for ``owner_id`` inside ``coach_phone_inference``."""
    bound = _INFERENCE_PROOF.get()
    if not bound or bound.get("principal") != owner_id:
        return {}
    return {"coach_phone": dict(bound["coach_phone"])}


def _public(entry: dict) -> dict:
    return {"pairing_id": entry["pairing_id"], "label": entry.get("label") or "iPhone",
            "revoked": bool(entry.get("revoked"))}


def _owned(entry: dict, principal_id: str, identity_id: str | None) -> bool:
    """A pairing belongs to the operator identity, so a later login can still see and revoke it."""
    return bool(identity_id) and entry.get("owner_identity_id") == identity_id


def _entries(payload: dict, principal_id: str, identity_id: str | None) -> list[dict]:
    state = extension_state_entry(payload, _EXTENSION, create=False) or {}
    pairings = state.get("node_pairings")
    if not isinstance(pairings, dict):
        return []
    return [
        entry for entry in pairings.values()
        if isinstance(entry, dict) and _owned(entry, principal_id, identity_id)
        and _PAIR_ID.fullmatch(str(entry.get("pairing_id") or ""))
    ]


def list_coach_phone_pairings(operator: AuthenticatedOperator) -> list[dict]:
    return [_public(entry) for entry in _entries(
        load_extension_state_payload(), operator.principal.principal_id, operator.operator_identity_id,
    )]


def list_coach_phone_pairings_for_principal(owner_principal_id: str) -> list[dict]:
    """Read-only owner-scoped phone pairing summaries for prompt mesh context."""
    principal_id = str(owner_principal_id or "").strip()
    if not principal_id:
        return []
    payload = load_extension_state_payload()
    state = extension_state_entry(payload, _EXTENSION, create=False) or {}
    pairings = state.get("node_pairings")
    if not isinstance(pairings, dict):
        return []
    return [
        _public(entry)
        for entry in pairings.values()
        if isinstance(entry, dict)
        and entry.get("owner_principal_id") == principal_id
        and _PAIR_ID.fullmatch(str(entry.get("pairing_id") or ""))
    ]


async def pair_coach_phone(operator: AuthenticatedOperator, label: str) -> dict:
    from src.auth.ownership import require_current_operator_identity

    async with get_session() as db:
        identity = await require_current_operator_identity(db, operator)
    principal = operator.principal.principal_id
    payload = load_extension_state_payload()
    if sum(not entry.get("revoked") for entry in _entries(payload, principal, identity.id)) >= 8:
        raise ValueError("coach_phone_pairing_limit")
    pairing_id = f"pairing-{uuid4().hex}"
    locator = _locator(pairing_id)
    # The owner identity and the sign-in secret digest are part of the entry's
    # only save, so no pairing is ever stored without them.
    entry, credential, _ = await create_pairing(
        payload, **locator, device_id=f"phone-{uuid4().hex}", pairing_id=pairing_id,
        owner_principal_id=principal, label=label, capability_scope=_SCOPE, data_purpose=_PURPOSE, policy=_POLICY,
        expected_revision=int(payload.get("revision") or 0),
        owner_binding={"owner_identity_id": identity.id, "owner_sign_in_digest": _sign_in_secret_digest()},
    )
    async with get_session() as db:
        db.add(_audit(principal, "coach_phone_paired", "Paired an iPhone for Coach", pairing_id))
    return {**_public(entry), "credential": credential}


def _audit(principal_id: str, event_type: str, summary: str, pairing_id: str) -> AuditEvent:
    # The pairing id and scope only: never the label, credential or device id.
    return AuditEvent(
        actor=principal_id, event_type=event_type, summary=summary,
        details_json=json.dumps({"pairing_id": pairing_id, "scope": _SCOPE}),
    )


async def revoke_coach_phone(operator: AuthenticatedOperator, pairing_id: str) -> dict:
    from src.auth.ownership import require_current_operator_identity

    async with get_session() as db:
        # Journal operations hold this same writer when rechecking the pairing.
        await db.execute(text("BEGIN IMMEDIATE"))
        identity = await require_current_operator_identity(db, operator)
        payload = load_extension_state_payload()
        locator = _locator(pairing_id)
        entry, _ = current_pairing(payload, **locator)
        if not entry or not _owned(entry, operator.principal.principal_id, identity.id):
            raise AuthFailure("coach_phone_pairing_invalid")
        if not entry.get("revoked"):
            entry = revoke_node_adapter_pairing_entry(payload, **locator)
            save_extension_state_payload(payload, expected_revision=int(payload.get("revision") or 0))
            db.add(_audit(
                operator.principal.principal_id, "coach_phone_revoked", "Revoked an iPhone's Coach pairing", pairing_id,
            ))
        return _public(entry)
