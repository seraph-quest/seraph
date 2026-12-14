"""Non-browser, exact-purpose pairing authority for the private Coach client."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import ClassVar
from ipaddress import ip_address, ip_network
import json
import re
from uuid import uuid4

from sqlalchemy import select, text
from sqlmodel import col

from src.auth.service import AuthenticatedOperator, AuthFailure, authenticate_principal
from src.db.engine import get_session
from src.db.models import AuditEvent, Secret
from src.extensions.node_pairing import NodePairingPolicy, PairingLifecycleState
from src.extensions.paired_edge import canonical_edge_scope, create_pairing, current_pairing, resolve_pairing_secret
from src.extensions.state import (
    extension_state_entry,
    load_extension_state_payload,
    revoke_node_adapter_pairing_entry,
    save_extension_state_payload,
    set_node_adapter_pairing_entry,
)
from src.vault.repository import secret_binding_digest

_EXTENSION = "seraph.coach-phone"
_SCOPE = "coach.use"
_PURPOSE = "coach_private"
_POLICY = NodePairingPolicy(allowed_capabilities=(_SCOPE,), allowed_data_purposes=(_PURPOSE,))
_PAIR_ID = re.compile(r"pairing-[0-9a-f]{32}")
_ITEM = r"[A-Za-z0-9_.:-]{1,128}"
_TAILNET_V4 = ip_network("100.64.0.0/10")
_TAILNET_V6 = ip_network("fd7a:115c:a1e0::/48")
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
_PARAMETER = {"kind": "(?:morning|evening)"}


def _route_pattern(template: str) -> re.Pattern[str]:
    parts = re.split(r"\{([a-z_]+)\}", template)
    pattern = "".join(
        re.escape(part) if index % 2 == 0 else _PARAMETER.get(part, _ITEM)
        for index, part in enumerate(parts)
    )
    return re.compile(pattern)


_ROUTE_PATTERNS = tuple((method, _route_pattern(template)) for method, template in COACH_PHONE_ROUTES)


def coach_phone_route_allowed(method: str, path: str) -> bool:
    return any(
        method == allowed and pattern.fullmatch(path) is not None
        for allowed, pattern in _ROUTE_PATTERNS
    )


def is_coach_phone_transport(*, scheme: str, host: str, peer: str | None) -> bool:
    if scheme != "https" or not host.endswith(".ts.net"):
        return False
    try:
        address = ip_address(peer or "")
    except ValueError:
        return False
    if address.version == 4:
        return address in _TAILNET_V4
    return address in _TAILNET_V6 or (
        address.ipv4_mapped is not None and address.ipv4_mapped in _TAILNET_V4
    )


@dataclass(frozen=True)
class CoachPhoneProof:
    pairing_id: str
    generation: int
    credential_ref: str
    vault_binding: str


@dataclass(frozen=True)
class CoachPhoneOperator(AuthenticatedOperator):
    """A revalidation ticket accepted by Coach only, never a browser session."""

    _phone_proof: CoachPhoneProof | None = field(default=None, repr=False, compare=False)
    # Elapsed time alone never ends a pairing (#1478): only revoking it, signing
    # out (revoking) its root login, or revoking the operator identity does.
    root_elapsed_exempt: ClassVar[bool] = True


async def _owner_root(principal_id: str, *, db=None) -> AuthenticatedOperator:
    """The pairing's root login, live until it is revoked; elapsed time is not a revocation."""
    try:
        return await authenticate_principal(principal_id, db=db, elapsed_exempt=True)
    except AuthFailure as exc:
        if exc.code == "session_revoked":
            raise AuthFailure("coach_phone_owner_signed_out") from exc
        raise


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
        secret = await resolve_pairing_secret(
            entry, state, extension_id=locator["extension_id"], reference=locator["reference"],
            presented_credential=credential,
        )
        current = await _owner_root(entry["owner_principal_id"])
    except (ValueError, KeyError) as exc:
        raise AuthFailure("coach_phone_pairing_invalid") from exc
    if (
        current.ownership_continuity != "stable"
        or not current.operator_identity_id
        or entry.get("owner_identity_id", current.operator_identity_id) != current.operator_identity_id
    ):
        raise AuthFailure("coach_phone_owner_signed_out")
    # The phone acts with its root's own grants. Its scope is the closed route
    # list (checked before authentication) and the pairing recheck inside every
    # Coach journal writer. A narrower grant set would differ from the root at
    # Coach turn admission, which refuses any operator whose grants changed.
    return CoachPhoneOperator(
        session_id=current.session_id,
        principal=current.principal,
        idle_expires_at=current.idle_expires_at,
        absolute_expires_at=current.absolute_expires_at,
        operator_identity_id=current.operator_identity_id,
        _phone_proof=CoachPhoneProof(pairing_id, state.generation, entry["credential_ref"], secret.binding_digest),
    )


async def require_current_coach_phone_identity(db, operator: CoachPhoneOperator) -> str:
    """Recheck the exact pairing generation and root while holding the Coach writer."""
    proof = operator._phone_proof
    if proof is None:
        raise AuthFailure("coach_phone_pairing_invalid")
    entry, state = _current(load_extension_state_payload(), proof.pairing_id)
    if (
        state.generation != proof.generation
        or entry["credential_ref"] != proof.credential_ref
        or entry.get("owner_principal_id") != operator.principal.principal_id
    ):
        raise AuthFailure("coach_phone_pairing_revoked")
    vault_entry = await db.scalar(select(Secret).where(
        col(Secret.key) == entry.get("credential_vault_key"),
        col(Secret.owner_principal_id) == operator.principal.principal_id,
        col(Secret.revoked_at).is_(None),
    ).execution_options(populate_existing=True))
    if vault_entry is None or secret_binding_digest(vault_entry) != proof.vault_binding:
        raise AuthFailure("coach_phone_pairing_revoked")
    current = await _owner_root(operator.principal.principal_id, db=db)
    if (
        current.session_id != operator.session_id
        or current.ownership_continuity != "stable"
        or current.operator_identity_id != operator.operator_identity_id
        or not current.operator_identity_id
    ):
        raise AuthFailure("coach_phone_owner_signed_out")
    return current.operator_identity_id


def _public(entry: dict) -> dict:
    return {"pairing_id": entry["pairing_id"], "label": entry.get("label") or "iPhone",
            "revoked": bool(entry.get("revoked"))}


def _owned(entry: dict, principal_id: str, identity_id: str | None) -> bool:
    """A pairing belongs to the operator identity, so a later login can still see and revoke it."""
    owner_identity = entry.get("owner_identity_id")
    if owner_identity and identity_id:
        return bool(owner_identity == identity_id)
    return bool(entry.get("owner_principal_id") == principal_id)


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
    entry, credential, revision = await create_pairing(
        payload, **locator, device_id=f"phone-{uuid4().hex}", pairing_id=pairing_id,
        owner_principal_id=principal, label=label, capability_scope=_SCOPE, data_purpose=_PURPOSE, policy=_POLICY,
        expected_revision=int(payload.get("revision") or 0),
    )
    # Bind the pairing to the operator identity as well as its root login, so a
    # later login of the same operator lists and revokes it.
    entry = {**entry, "owner_identity_id": identity.id}
    set_node_adapter_pairing_entry(payload, **locator, pairing=dict(entry))
    save_extension_state_payload(payload, expected_revision=revision)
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
