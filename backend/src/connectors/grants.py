"""Connector read grants (#1309, slice 3; design §3.1).

Owned by ``seraph.authority.v1``. A ``ConnectorGrant`` lets reads of one
``kind: read`` capability of one connection happen, within the selector values
the operator picked. It has **no expiry**: it ends only when the operator
revokes it, when Disconnect revokes its connection, or when the connection's
revision moves (for example to ``needs_reconnect``). ``how_far_back`` is a
selector (which items a read may take), never a lifetime.

Selectors (the capability's ``grant_selectors``, closed set from the manifest
schema) are canonical JSON: each item selector (``label``, ``channel``,
``conversation``, ``calendar``, ``repository``) is a sorted list of distinct
provider ids; ``how_far_back`` is a whole number of days. A grant names a value
for every selector its capability declares, so a grant can never mean "all".
A read request names every selector too, each within the grant: item values a
subset of the grant's, ``how_far_back`` at most the grant's.

Creating and revoking a grant is operator authority, not new connector work,
so it is never gated by the connectors seam (as the mail and calendar consent
routes are not). Each change is one writer transaction with its audit row.

Importing this module creates nothing: no task, timer, session or file.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any, Mapping

from .credentials import refusal_for
from .sdk import ConnectorBinding, ConnectorRefused
from .store import ConnectorOwner, add_audit, begin_write, load_row, now

ITEM_SELECTORS = frozenset({"label", "channel", "conversation", "calendar", "repository"})
HOW_FAR_BACK = "how_far_back"
MAX_SELECTOR_VALUES = 200
MAX_SELECTOR_VALUE = 256
MAX_HOW_FAR_BACK_DAYS = 36500


def _value(item: Any) -> str:
    if (type(item) is not str or not 1 <= len(item) <= MAX_SELECTOR_VALUE
            or any(ord(char) < 32 or ord(char) == 127 for char in item)):
        raise ConnectorRefused("connector_selectors_invalid")
    return item


def canonical_selectors(capability: Any, selectors: Any) -> dict[str, Any]:
    """Exactly the capability's selectors, each well formed; else ``connector_selectors_invalid``."""
    if not isinstance(selectors, Mapping) or set(selectors) != set(capability.grant_selectors):
        raise ConnectorRefused("connector_selectors_invalid")
    result: dict[str, Any] = {}
    for name in sorted(selectors):
        value = selectors[name]
        if name == HOW_FAR_BACK:
            if type(value) is not int or not 1 <= value <= MAX_HOW_FAR_BACK_DAYS:
                raise ConnectorRefused("connector_selectors_invalid")
            result[name] = value
            continue
        if name not in ITEM_SELECTORS or not isinstance(value, (list, tuple)):
            raise ConnectorRefused("connector_selectors_invalid")
        values = sorted({_value(item) for item in value})
        if not 1 <= len(values) <= MAX_SELECTOR_VALUES or len(values) != len(value):
            raise ConnectorRefused("connector_selectors_invalid")
        result[name] = values
    return result


def within(requested: Mapping[str, Any], granted: Mapping[str, Any]) -> bool:
    """Whether canonical ``requested`` selectors are a subset of canonical ``granted`` ones."""
    if set(requested) != set(granted):
        return False
    for name, value in requested.items():
        if name == HOW_FAR_BACK:
            if value > granted[name]:
                return False
        elif not set(value) <= set(granted[name]):
            return False
    return True


def selectors_json(selectors: Mapping[str, Any]) -> str:
    return json.dumps(selectors, sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True)
class GrantSnapshot:
    """What a read job was admitted under; the provider sees this, never the row."""
    grant_id: str
    revision: int
    capability_id: str
    selectors: Mapping[str, Any]
    data_classes: tuple[str, ...]
    model_egress_allowed: bool


def project(row: Any) -> dict[str, Any]:
    return {"grant_id": row.grant_id, "connector_id": row.connector_id, "connection_id": row.connection_id,
            "connection_revision": row.connection_revision, "capability_id": row.capability_id,
            "selectors": json.loads(row.selectors_json), "data_classes": json.loads(row.data_classes_json),
            "model_egress_allowed": bool(row.model_egress_allowed), "state": row.state, "revision": row.revision}


def grant_projection(connector_id: str, *, grant_id: str, connection_id: str, connection_revision: int,
                     state: str, **extras: Any) -> dict[str, Any]:
    """Build one consent-as-grant projection (#1587): the one shape every provider emits.

    Each provider's ``consent_as_grant`` surfaces an existing consent row as a
    grant through this builder, so the shared identity keys (``grant_id``,
    ``connector_id``, ``connection_id``, ``connection_revision``, ``state``) cannot
    drift between providers. The provider passes its own permission extras (Gmail's
    ``source_read_allowed``, Calendar's ``allow_remote_model``, GitHub's
    ``permitted_actions``, Forgejo's ``read_consent_revision``) and ``revision`` when
    its projection governs one. The shared keys cannot be overwritten by ``extras``
    (a duplicate keyword is a ``TypeError`` at the call).

    Documented derivation rules (#1587):

    * ``grant_id`` is the consent's own stable id where the consent table has one
      (Gmail and Calendar ``consent_id``, GitHub ``consent_id``). Forgejo's read
      consent is columns on the connection row with no id of its own, so its grant
      id is synthesized from the connection id (``forgejo.read-consent.<id>``).
    * ``revision`` is the revision the grant governs: Gmail's consent
      ``source_revision`` and Calendar's consent ``revision``. GitHub's consent
      carries no separate grant revision (its state follows ``consent_revoked_at``);
      Forgejo names its governed revision ``read_consent_revision`` instead.
    * Secrets never enter a projection: no vault key, token, binding, fingerprint
      or digest. Each provider's exact-dict test (#1553 M3/M4/M5) pins its full
      key set, and ``tests/test_connector_grant_projection_1587.py`` pins the
      shared core across all four.
    """
    projection: dict[str, Any] = {"grant_id": grant_id, "connector_id": connector_id,
                                  "connection_id": connection_id, "connection_revision": connection_revision,
                                  "state": state}
    projection.update(extras)
    return projection


def snapshot(row: Any) -> GrantSnapshot:
    return GrantSnapshot(row.grant_id, row.revision, row.capability_id, json.loads(row.selectors_json),
                         tuple(json.loads(row.data_classes_json)), bool(row.model_egress_allowed))


def grant_refusal(grant: Any, connection: Any, owner: ConnectorOwner, *, expected_revision: int,
                  capability_id: str) -> str | None:
    """Why a grant does not cover a read now; None when it does. ``connection`` was already checked."""
    if grant is None or grant.owner_principal_id != owner.principal_id or grant.connection_id != connection.connection_id:
        return "connector_grant_not_found"
    if grant.state != "active":
        return "connector_grant_revoked"
    if grant.revision != expected_revision or grant.connection_revision != connection.revision:
        return "connector_grant_changed"
    if grant.capability_id != capability_id:
        return "connector_grant_capability_mismatch"
    return None


async def load_grant(db: Any, grant_id: str) -> Any:
    from src.db.models import ConnectorGrant
    return await db.get(ConnectorGrant, grant_id, populate_existing=True)


async def create_grant(owner: ConnectorOwner, binding: ConnectorBinding, connection_id: str, *,
                       expected_connection_revision: int, capability_id: str, selectors: Mapping[str, Any],
                       model_egress_allowed: bool = False) -> dict[str, Any]:
    """Grant reads of one capability within ``selectors``; contacts nothing."""
    from src.db.engine import get_session
    from src.db.models import ConnectorGrant
    capability = binding.manifest.capability(capability_id)
    if capability is None or capability.kind != "read":
        raise ConnectorRefused("connector_capability_not_readable")
    canonical = canonical_selectors(capability, selectors)
    if type(model_egress_allowed) is not bool:
        raise ConnectorRefused("connector_grant_invalid")
    async with get_session() as db:
        await begin_write(db)
        row = await load_row(db, connection_id)
        code = refusal_for(row, owner, binding, expected_connection_revision)
        if code is not None:
            raise ConnectorRefused(code)
        granted_scopes = set(json.loads(row.granted_scopes_json or "[]"))
        if granted_scopes and not set(capability.scopes) <= granted_scopes:
            # The provider reported the scopes it granted and this capability needs one it did not.
            raise ConnectorRefused("connector_scope_not_granted")
        grant = ConnectorGrant(owner_principal_id=owner.principal_id, owner_session_id=owner.session_id,
                               connector_id=binding.connector_id, connection_id=connection_id,
                               connection_revision=row.revision, capability_id=capability_id,
                               selectors_json=selectors_json(canonical),
                               data_classes_json=json.dumps(list(capability.data_classes)),
                               model_egress_allowed=model_egress_allowed, state="active", revision=1,
                               created_at=now(), updated_at=now())
        db.add(grant)
        await db.flush()
        add_audit(db, "connector_grant_created", f"Connector {binding.connector_id}: read grant created",
                  {"connector_id": binding.connector_id, "connection_id": connection_id, "grant_id": grant.grant_id,
                   "capability_id": capability_id, "connection_revision": row.revision,
                   "selector_names": sorted(canonical), "model_egress_allowed": model_egress_allowed},
                  actor="operator", risk_level="low")
        return project(grant)


async def revoke_grant(owner: ConnectorOwner, grant_id: str, *, expected_revision: int) -> dict[str, Any]:
    """The operator revokes a grant; effective at commit (the next page of a running read is refused)."""
    from src.db.engine import get_session
    async with get_session() as db:
        await begin_write(db)
        grant = await load_grant(db, grant_id)
        if grant is None or grant.owner_principal_id != owner.principal_id:
            raise ConnectorRefused("connector_grant_not_found")
        if grant.state == "revoked":
            return project(grant)
        if grant.revision != expected_revision:
            raise ConnectorRefused("connector_grant_changed")
        old = grant.revision
        grant.state, grant.revision, grant.updated_at = "revoked", old + 1, now()
        add_audit(db, "connector_grant_revoked", f"Connector {grant.connector_id}: read grant revoked",
                  {"connector_id": grant.connector_id, "connection_id": grant.connection_id, "grant_id": grant_id,
                   "old_revision": old, "new_revision": grant.revision, "reason": "operator"},
                  actor="operator", risk_level="low")
        return project(grant)


async def replace_grants(owner: ConnectorOwner, binding: ConnectorBinding, connection_id: str, *,
                         expected_connection_revision: int, grants: list[Mapping[str, Any]],
                         replace: list[Mapping[str, Any]], model_egress_allowed: bool = False) -> list[dict[str, Any]]:
    """Revoke ``replace`` and create ``grants`` in one writer transaction: all of it or none (slice 5).

    ``grants`` is a list of ``{capability_id, selectors}``; ``replace`` a list of
    ``{grant_id, expected_revision}`` that must be exactly every active grant
    of this connection at its current revision (else ``connector_grant_changed``). Any refusal rolls the whole change back, so "Change" on
    the Accounts card never leaves old and new grants active together. An
    empty ``grants`` with a non-empty ``replace`` stops reading. Contacts nothing.
    """
    from src.db.engine import get_session
    from src.db.models import ConnectorGrant
    if type(model_egress_allowed) is not bool or not isinstance(grants, list) or not isinstance(replace, list):
        raise ConnectorRefused("connector_grant_invalid")
    if (not grants and not replace) or len(grants) > 16 or len(replace) > 64:
        raise ConnectorRefused("connector_grant_invalid")
    planned = []
    for item in grants:
        if not isinstance(item, Mapping) or set(item) != {"capability_id", "selectors"}:
            raise ConnectorRefused("connector_grant_invalid")
        capability = binding.manifest.capability(item["capability_id"]) if type(item["capability_id"]) is str else None
        if capability is None or capability.kind != "read":
            raise ConnectorRefused("connector_capability_not_readable")
        planned.append((capability, canonical_selectors(capability, item["selectors"])))
    revoking = []
    for item in replace:
        if (not isinstance(item, Mapping) or set(item) != {"grant_id", "expected_revision"}
                or type(item["grant_id"]) is not str or type(item["expected_revision"]) is not int):
            raise ConnectorRefused("connector_grant_invalid")
        revoking.append((item["grant_id"], item["expected_revision"]))
    async with get_session() as db:
        await begin_write(db)
        row = await load_row(db, connection_id)
        code = refusal_for(row, owner, binding, expected_connection_revision)
        if code is not None:
            raise ConnectorRefused(code)
        granted_scopes = set(json.loads(row.granted_scopes_json or "[]"))
        from sqlalchemy import select
        active = (await db.execute(select(ConnectorGrant).where(
            ConnectorGrant.connection_id == connection_id, ConnectorGrant.state == "active"))).scalars().all()
        if {(grant.grant_id, grant.revision) for grant in active} != set(revoking) or len(set(revoking)) != len(revoking):
            # The change replaces exactly what the operator saw: a grant made meanwhile (another tab)
            # or one that moved since cannot survive it, so the whole change is refused.
            raise ConnectorRefused("connector_grant_changed")
        for grant_id, expected in revoking:
            grant = await load_grant(db, grant_id)
            if (grant is None or grant.owner_principal_id != owner.principal_id
                    or grant.connection_id != connection_id):
                raise ConnectorRefused("connector_grant_not_found")
            if grant.state != "active":
                raise ConnectorRefused("connector_grant_revoked")
            if grant.revision != expected:
                raise ConnectorRefused("connector_grant_changed")
            old = grant.revision
            grant.state, grant.revision, grant.updated_at = "revoked", old + 1, now()
            add_audit(db, "connector_grant_revoked", f"Connector {grant.connector_id}: read grant revoked",
                      {"connector_id": grant.connector_id, "connection_id": connection_id, "grant_id": grant_id,
                       "old_revision": old, "new_revision": grant.revision, "reason": "operator_replaced"},
                      actor="operator", risk_level="low")
        created = []
        for capability, canonical in planned:
            if granted_scopes and not set(capability.scopes) <= granted_scopes:
                raise ConnectorRefused("connector_scope_not_granted")
            grant = ConnectorGrant(owner_principal_id=owner.principal_id, owner_session_id=owner.session_id,
                                   connector_id=binding.connector_id, connection_id=connection_id,
                                   connection_revision=row.revision, capability_id=capability.capability_id,
                                   selectors_json=selectors_json(canonical),
                                   data_classes_json=json.dumps(list(capability.data_classes)),
                                   model_egress_allowed=model_egress_allowed, state="active", revision=1,
                                   created_at=now(), updated_at=now())
            db.add(grant)
            await db.flush()
            add_audit(db, "connector_grant_created", f"Connector {binding.connector_id}: read grant created",
                      {"connector_id": binding.connector_id, "connection_id": connection_id,
                       "grant_id": grant.grant_id, "capability_id": capability.capability_id,
                       "connection_revision": row.revision, "selector_names": sorted(canonical),
                       "model_egress_allowed": model_egress_allowed, "replaces": [item[0] for item in revoking]},
                      actor="operator", risk_level="low")
            created.append(project(grant))
        return created


async def revoke_connection_grants_in(db: Any, connection_id: str) -> int:
    """Inside Disconnect's first transaction: every active grant on the connection goes to ``revoked``."""
    from sqlalchemy import select
    from src.db.models import ConnectorGrant
    rows = (await db.execute(select(ConnectorGrant).where(ConnectorGrant.connection_id == connection_id,
                                                          ConnectorGrant.state == "active"))).scalars().all()
    for grant in rows:
        grant.state, grant.revision, grant.updated_at = "revoked", grant.revision + 1, now()
    return len(rows)


async def list_grants(owner: ConnectorOwner, connection_id: str) -> list[dict[str, Any]]:
    from sqlalchemy import select
    from src.db.engine import get_session
    from src.db.models import ConnectorGrant
    async with get_session() as db:
        rows = (await db.execute(select(ConnectorGrant).where(
            ConnectorGrant.owner_principal_id == owner.principal_id, ConnectorGrant.connection_id == connection_id)
            .order_by(ConnectorGrant.created_at, ConnectorGrant.grant_id))).scalars().all()
        return [project(row) for row in rows]


__all__ = ["GrantSnapshot", "canonical_selectors", "create_grant", "grant_projection", "grant_refusal", "list_grants",
           "load_grant", "project", "replace_grants", "revoke_connection_grants_in", "revoke_grant", "selectors_json",
           "snapshot", "within"]
