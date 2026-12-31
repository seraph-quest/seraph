"""Production owner cutover for Cordis runtime domains (#1019; reused by #1020).

An ordered manifest names each domain whose default owner becomes Cordis, with
its prerequisites. At boot, after the host has started, every registered domain
that has never been cut over is moved forward through the real fenced
``transition_owner`` sequence (ready -> draining -> blocked at epoch+1 with owner
``cordis`` -> ready on the running child's boot proof) in one writer
transaction, together with a once-marker audit event. A domain whose Cordis
provider is not built or not admitting stays ``blocked`` with the host's exact
fix; a later boot with a ready host completes it. Once marked, a domain is
never re-cut by boot: an operator rollback to legacy is sticky.

Operators move a domain either way, live, through the authenticated runtime
composition API, at a higher epoch, with an audit event. Moving a domain to
Cordis requires its prerequisites to be Cordis-owned, and a rollback to legacy
is refused while a dependent domain is Cordis-owned. In production the backend's
composition holds the exclusive workspace owner lease for its whole life
(``runtime_workspace_owner``), so no backup or restore can observe a
transition; a production process without that lease refuses every transition.
A development backend started by a managed launcher holds it too (#1210). A
server or test process started directly takes no lease, so a backup taken there
while a transition runs has no such protection.

In-flight legacy turns are not bound to the owner row, so a process-local gate
tracks them: a transition refuses while one is active, and no new legacy turn
starts while a transition runs.
"""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import logging

from .ownership import (DOMAINS, PRESETS_DOMAIN, RECOVERY_EVENT, CompositionBindingError,
                        CompositionDependency, _checked_row, composition_writer, inventory,
                        legacy_composition_digest, transition_owner)
from .trust import COACH_DOMAIN
from .trust import PIN_REFUSED_REASON, is_pinned_domain, record_pin_refusal

logger = logging.getLogger(__name__)
CUTOVER_EVENT = "runtime_composition_domain_cutover"
OPERATOR_EVENT = "runtime_composition_operator_transition"
# A boot step on an already marked domain: finishing its cutover or refreshing its digest.
BOOT_EVENT = "runtime_composition_domain_boot_transition"
NATIVE_MIGRATION_EVENT = "runtime_composition_native_migration"
TARGETS = frozenset({"legacy", "cordis", "native"})
# #1211 decision R2/R3: the once-only retirement of the legacy owner as a target.
RETIREMENT_EVENT = "runtime_composition_legacy_retired"
LEGACY_RETIRED_REASON = "composition_legacy_retired"
# The typed block a legacy in-process loop gives once the legacy owner is retired.
LEGACY_LOOP_RETIRED_REASON = "legacy_owner_retired"
LEGACY_LOOP_RETIRED_RECOVERY = ("The legacy owner is retired on this workspace (#1211), so this domain no longer "
                                "runs the in-process loop. Restart Seraph so the boot cutover moves it to Cordis "
                                "(./manage.sh -e dev local up, or ./manage.sh -e prod up -d --build under Docker); "
                                "to go back to an older release, restore the pre-retirement backup named in Settings.")


def legacy_loop_retired_status(owner_epoch: int | None, **extra) -> dict:
    return {"loop": "blocked", "owner_epoch": owner_epoch, "reason": LEGACY_LOOP_RETIRED_REASON,
            "recovery": LEGACY_LOOP_RETIRED_RECOVERY, **extra}


@dataclass(frozen=True)
class CutoverDomain:
    domain: str
    prerequisites: tuple[str, ...] = ()


_MANIFEST: list[CutoverDomain] = []


def register_cutover_domain(domain: str, *, prerequisites: tuple[str, ...] = ()) -> CutoverDomain:
    """Add one domain to the ordered default-cutover manifest.

    Prerequisites must already be registered, so manifest order is a valid
    cutover order. Registering the same domain twice is refused.
    """
    known = {entry.domain for entry in _MANIFEST}
    if is_pinned_domain(domain):
        # ADR-036 §3: a pinned trust domain is never in the cutover manifest.
        raise CompositionBindingError(PIN_REFUSED_REASON)
    if domain not in DOMAINS or domain in known:
        raise CompositionBindingError("composition_cutover_domain_invalid")
    if any(item not in known for item in prerequisites):
        raise CompositionBindingError("composition_cutover_prerequisite_unknown")
    entry = CutoverDomain(domain, tuple(prerequisites))
    _MANIFEST.append(entry)
    return entry


def cutover_manifest() -> tuple[CutoverDomain, ...]:
    return tuple(_MANIFEST)


# Every turn binds the reviewed presets (#1020), so they are cut over first; the
# chat loop, unattended guardian turns and delegated child turns each need them.
register_cutover_domain(PRESETS_DOMAIN)
register_cutover_domain("seraph.agent-loop.v1", prerequisites=(PRESETS_DOMAIN,))
register_cutover_domain("seraph.guardian.v1", prerequisites=(PRESETS_DOMAIN,))
# Delegated children run only under the Cordis chat loop: delegation needs agent-loop on
# Cordis, so its owner row never reads Cordis while specialists still run in-process on the
# legacy orchestrator, and agent-loop's legacy gate is drained before delegation moves.
register_cutover_domain("seraph.delegation.v1", prerequisites=(PRESETS_DOMAIN, "seraph.agent-loop.v1"))
register_cutover_domain("seraph.board-workers.v1", prerequisites=(PRESETS_DOMAIN,))
# #1025: the scheduler timer lifecycle, then the WorkBoard dispatcher lifecycle.
# Both are drained before any live flip (``runtime_plugins.lifecycle``).
register_cutover_domain("seraph.scheduler.v1")
register_cutover_domain("seraph.dispatch.v1", prerequisites=("seraph.scheduler.v1",))
# #1208 (design #1026 §2): the interface domains come last, settings and HTTP
# first; the WebSocket interface needs HTTP. The pinned Python provider host is
# never in the manifest. Boot cuts them over only on its own proof
# (``PROOF_GATED_DOMAINS``, #1211); their plugins only report readiness, so
# legacy loses nothing while a domain waits.
register_cutover_domain("seraph.settings.v1")
register_cutover_domain("seraph.http.v1", prerequisites=("seraph.settings.v1",))
register_cutover_domain("seraph.websocket.v1", prerequisites=("seraph.http.v1",))
# ADR-036 §5 capability seams (#1327 browser, #1330 documents, #1331 MCP external adapters, #1333 mail, #1334 calendar, #1335 GitHub, #1309 connectors): optional capability domains with
# no prerequisite. Proof-gated like the interfaces. The legacy owner runs the
# identical Python provider, so legacy loses nothing while a domain waits.
register_cutover_domain("seraph.browser.v1")
# #1209 (design #1026 §2): the optional observer and channel interfaces, also
# proof-gated. They are ``required: false``: a Cordis owner whose child does
# not prove the plugin only leaves that domain's adapters inactive, reported
# degraded with the fix (``runtime_plugins.adapters``); nothing else is fenced.
register_cutover_domain("seraph.observer.v1")
register_cutover_domain("seraph.channels.v1")
register_cutover_domain("seraph.documents.v1")
register_cutover_domain("seraph.sandbox.v1")  # #1329
register_cutover_domain("seraph.repository.v1")  # #1328
register_cutover_domain("seraph.external-adapters.v1")
register_cutover_domain("seraph.mail.v1")  # #1333
register_cutover_domain("seraph.calendar.v1")  # #1334
register_cutover_domain("seraph.github.v1")  # #1335
register_cutover_domain("seraph.connectors.v1")  # #1309
register_cutover_domain(COACH_DOMAIN)  # #1471
# #1211 decision R1: the remaining transferable domains. goals, memory and artifacts use the facade
# activation #1342 built (``ProviderWorker.activate_facades``); the other five are decided by their
# plugins in the running tree. Inference is pinned instead (``trust.TRUST_SERVICES``). Proof-gated:
# each moves only on this boot's proof, so a host without a running tree keeps its legacy owner,
# the same Python mechanism, ready.
FACADE_CUTOVER_DOMAINS = ("seraph.goals.v1", "seraph.memory.v1", "seraph.artifacts.v1")
R1_DOMAINS = (*FACADE_CUTOVER_DOMAINS, "seraph.capabilities.v1", "seraph.research.v1",
              "seraph.source-extraction.v1", "seraph.conversation.v1", "seraph.connections.v1")
for _domain in R1_DOMAINS:
    register_cutover_domain(_domain)


# ---------------------------------------------------------------- legacy turn gate

class LegacyTurnGate:
    """Process-local registry of legacy turns per domain (single-process host)."""

    def __init__(self):
        self.active: dict[str, int] = {}
        # A count, not a set: overlapping transitions keep the gate closed until the last ends.
        self.closed: Counter[str] = Counter()

    def enter(self, domain: str) -> None:
        if self.closed[domain] > 0:
            raise CompositionBindingError("composition_transition_in_progress")
        self.active[domain] = self.active.get(domain, 0) + 1

    def leave(self, domain: str) -> None:
        if self.active.get(domain, 0) > 0:
            self.active[domain] -= 1

    @contextmanager
    def quiesced(self, domain: str):
        # Check and close in one synchronous step: no await between them.
        if self.active.get(domain, 0) > 0:
            raise CompositionBindingError("composition_not_quiescent")
        self.closed[domain] += 1
        try:
            yield
        finally:
            self.closed[domain] -= 1
            if self.closed[domain] <= 0:
                del self.closed[domain]


legacy_turns = LegacyTurnGate()


# ---------------------------------------------------------------- transitions

def _require_owner_lease() -> None:
    """Production transitions run only while this process holds the workspace owner lease."""
    from config.settings import settings
    from src.workspace.production import runtime_workspace_owner_held
    if settings.deployment_environment.strip().lower() in {"prod", "production"} and not runtime_workspace_owner_held():
        logger.error("Refusing a Cordis owner transition: this production process does not hold the runtime "
                     "workspace owner lease, so a backup or restore could observe it")
        raise CompositionBindingError("composition_owner_lease_missing")


def _selected_by_profile(domain: str) -> bool:
    from .composition import DROPPABLE_BUNDLES
    from .profiles import OPT_IN_BUNDLES, booted_profile
    from .trust import DOMAIN_BUNDLES
    booted = booted_profile()
    bundle = DOMAIN_BUNDLES.get(domain)
    if bundle in OPT_IN_BUNDLES:
        return booted is not None and bundle in booted.profile.bundles
    return booted is None or not any(domain in plugins and bundle not in booted.profile.bundles
                                     for bundle, plugins in DROPPABLE_BUNDLES.items())


def _check_dependencies(rows, domain: str, target: str) -> None:
    """Cordis needs Cordis-owned prerequisites; legacy needs no Cordis-owned dependent."""
    entry = next(item for item in _MANIFEST if item.domain == domain)
    if target == "cordis" and any(rows.get(item) is None or rows[item].owner_kind != "cordis"
                                  for item in entry.prerequisites):
        raise CompositionBindingError("composition_prerequisite_not_cordis")
    if target == "legacy" and any(domain in item.prerequisites and rows.get(item.domain) is not None
                                  and rows[item.domain].owner_kind == "cordis" for item in _MANIFEST):
        raise CompositionBindingError("composition_dependent_cordis_owned")


def _pending_digest(domain: str) -> str:
    """Owner digest of a Cordis provider that is not yet built in this boot."""
    return hashlib.sha256(json.dumps({"schema": "seraph-cordis-pending.v1", "runtime_domain": domain},
                                     sort_keys=True).encode()).hexdigest()


def _host_digest(host, domain: str) -> str | None:
    reviewed = getattr(host, "reviewed", None)
    if host is None or not getattr(host, "admitting", False) or reviewed is None:
        return None
    return (reviewed.plugin_digests or {}).get(domain)


# Cut over at boot only on this boot's proof (the running tree composes and proves the domain's plugin);
# otherwise they stay on the legacy owner, the same Python mechanism, instead of turning blocked.
# #1025: the scheduler timer and WorkBoard dispatcher lifecycles.
# #1211 PR B: the interface, adapter and capability-seam domains too. They were operator-only
# (review B1 on #1351) because a crashed child could close a Cordis-owned interface while the
# worker lived; the tree now runs in the managed supervisor, whose loss ends the worker as well.
# A profile that does not compose a plugin (headless drops the cockpit) leaves its domain legacy.
PROOF_GATED_DOMAINS = frozenset({"seraph.scheduler.v1", "seraph.dispatch.v1",
                                 "seraph.settings.v1", "seraph.http.v1", "seraph.websocket.v1",
                                 "seraph.observer.v1", "seraph.channels.v1",  # #1209 adapters
                                 "seraph.browser.v1",  # #1327
                                 "seraph.documents.v1",  # #1330
                                 "seraph.sandbox.v1",  # #1329
                                 "seraph.repository.v1",  # #1328
                                 "seraph.external-adapters.v1",  # #1331
                                 "seraph.mail.v1",  # #1333
                                 "seraph.calendar.v1",  # #1334
                                 "seraph.github.v1",  # #1335
                                 "seraph.connectors.v1",  # #1309
                                 COACH_DOMAIN,  # #1471
                                 *R1_DOMAINS})  # #1211


def _proved_now(host, domain: str, *, target: str = "cordis") -> bool:
    from .ownership import _boot_proved
    digest = _host_digest(host, domain)
    return digest is not None and _boot_proved(domain, target, digest, host)


async def _step(db, domain, *, owner_kind, epoch, digest, state, host=None):
    row = (await inventory(db))[domain]
    expected = _checked_row(row)
    await transition_owner(db, runtime_domain=domain, expected=expected, expected_state=row.state, owner_kind=owner_kind,
                           epoch=epoch, composition_digest=digest, state=state, boot_host=host)


async def _move(db, domain: str, target: str, host) -> None:
    """The fenced forward sequence inside one composition writer transaction."""
    row = (await inventory(db))[domain]
    current = _checked_row(row)
    if target == "legacy":
        target_digest = legacy_composition_digest(domain)
    else:
        target_digest = _host_digest(host, domain) or _pending_digest(domain)
    if (current.owner_kind, current.composition_digest, row.state) == (target, target_digest, "ready"):
        return
    if row.state == "ready":
        await _step(db, domain, owner_kind=current.owner_kind, epoch=current.epoch,
                    digest=current.composition_digest, state="draining")
    if not ((current.owner_kind, current.composition_digest) == (target, target_digest) and row.state == "blocked"):
        await _step(db, domain, owner_kind=target, epoch=current.epoch + 1, digest=target_digest, state="blocked")
    # Ready only on a boot proof: the fixed legacy digest, or this boot's admitting child.
    if target == "legacy" or _host_digest(host, domain) == target_digest:
        row = (await inventory(db))[domain]
        await _step(db, domain, owner_kind=target, epoch=row.epoch, digest=target_digest, state="ready", host=host)


async def _audit(db, event_type: str, details: dict, *, actor: str) -> None:
    from src.db.models import AuditEvent
    db.add(AuditEvent(session_id=None, actor=actor, event_type=event_type,
                      summary="Runtime composition owner cutover", details_json=json.dumps(details, sort_keys=True)))
    await db.flush()


async def _cut_over_domains(db) -> set[str]:
    from sqlalchemy import select
    from src.db.models import AuditEvent
    # Either the default cutover or any operator transition marks the domain: after
    # that, boot never moves it again (an operator rollback is sticky).
    rows = (await db.execute(select(AuditEvent.details_json).where(
        AuditEvent.event_type.in_((CUTOVER_EVENT, OPERATOR_EVENT))))).scalars()
    done = set()
    for raw in rows:
        try:
            done.add(json.loads(raw or "{}").get("runtime_domain"))
        except ValueError:
            continue
    return done


async def transition_domain(domain: str, target: str, *, host, actor: str, expected_epoch: int | None = None,
                            reason: str = "operator") -> dict:
    """Move one manifest domain to ``target`` at a higher epoch; returns the new row."""
    from src.db.engine import get_session
    from src.workspace.lifecycle import lifecycle_fence_marker
    if is_pinned_domain(domain):
        # Refused before any writer opens, so the audit row commits on its own.
        await record_pin_refusal(domain, target=target, actor=actor, path="transition_domain")
        raise CompositionBindingError(PIN_REFUSED_REASON)
    if domain not in {entry.domain for entry in _MANIFEST} or target not in TARGETS:
        raise CompositionBindingError("composition_cutover_domain_invalid")
    if target == "native" and domain != COACH_DOMAIN:
        raise CompositionBindingError("composition_cutover_domain_invalid")
    if target == "legacy" and await legacy_retired():
        # #1211: after the retirement no transferable domain moves back to the legacy owner. Rollback is a
        # re-cut over at a new epoch, or the previous release with the pre-retirement backup.
        raise CompositionBindingError(LEGACY_RETIRED_REASON)
    if domain == COACH_DOMAIN and target == "legacy":
        raise CompositionBindingError("coach_requires_native_or_cordis")
    if target in {"cordis", "native"} and not _selected_by_profile(domain):
        # #1210: this boot's host does not compose the plugin, so no boot proof can arrive. The row would
        # stay blocked, also after going back to a profile that selects it.
        raise CompositionBindingError("composition_bundle_not_selected")
    if domain == COACH_DOMAIN and not _proved_now(host, domain, target=target):
        raise CompositionBindingError(
            "native_boot_proof_missing" if target == "native" else "cordis_boot_proof_missing"
        )
    _require_owner_lease()
    with legacy_turns.quiesced(domain), lifecycle_fence_marker():
        async with get_session() as db:
            async with composition_writer(db):
                rows = await inventory(db)
                row = rows.get(domain)
                if row is None:
                    raise CompositionBindingError("composition_dependency_missing")
                if expected_epoch is not None and row.epoch != expected_epoch:
                    raise CompositionBindingError("composition_owner_changed")
                _check_dependencies(rows, domain, target)
                if target == "legacy" and await _retired_in(db):
                    # Re-checked in the writer: the retirement and this move never interleave.
                    raise CompositionBindingError(LEGACY_RETIRED_REASON)
                prior = _checked_row(row).payload() | {"state": row.state}
                await _move(db, domain, target, host)
                current = (await inventory(db))[domain]
                details = {"runtime_domain": domain, "prior": prior, "target": target, "reason": reason,
                           "owner_kind": current.owner_kind, "epoch": current.epoch, "state": current.state}
                await _audit(db, OPERATOR_EVENT if actor != "boot" else CUTOVER_EVENT, details, actor=actor)
                return details


def _is_native_composition_host(host) -> bool:
    """Whether ``host`` is the ADR-026 D3 native Python + Rust host (#1622)."""
    from .native_host import CompositionHostKind

    return getattr(host, "host_mode", None) == CompositionHostKind.NATIVE_PYTHON_RUST.value


async def migrate_cordis_rows_for_native_host(host) -> list[dict]:
    """Safely migrate upgraded ``owner_kind == 'cordis'`` rows back to Python on native boot (#1622).

    Walks ``reversed(_MANIFEST)`` (dependents before prerequisites) so dependency
    ordering is respected, never touches pinned ``seraph-trust`` domains, defers
    retired workspaces (``PRAGMA user_version >= LEGACY_RETIRED_SCHEMA``) without
    mutating rows, migrates ``COACH_DOMAIN`` to ``owner_kind == 'native'`` when
    ``COACH_BUNDLE`` is selected and ``host`` proves it (deferring with
    ``coach_bundle_not_selected`` or ``native_boot_proof_missing`` otherwise),
    checks ``_check_dependencies`` on refreshed rows before every move, advances
    epochs monotonically through ``_move``, and records a
    ``runtime_composition_native_migration`` audit event per migrated or
    retired-deferred domain.
    """
    from src.db.engine import get_session
    from src.workspace.lifecycle import lifecycle_fence_marker

    if not getattr(host, "admitting", False):
        return [{"runtime_domain": "seraph.python-host.v1", "action": "deferred",
                 "reason": "native_host_not_admitting"}]
    try:
        _require_owner_lease()
    except CompositionBindingError as exc:
        return [{"runtime_domain": entry.domain, "action": "deferred", "reason": exc.reason_code}
                for entry in _MANIFEST]

    receipts: list[dict] = []
    for entry in reversed(_MANIFEST):
        if is_pinned_domain(entry.domain):
            continue
        try:
            with legacy_turns.quiesced(entry.domain), lifecycle_fence_marker():
                async with get_session() as db:
                    async with composition_writer(db):
                        rows = await inventory(db)
                        row = rows.get(entry.domain)
                        if row is None:
                            continue
                        if entry.domain == COACH_DOMAIN:
                            if row.owner_kind == "cordis" and await _retired_in(db):
                                details = {
                                    "runtime_domain": entry.domain,
                                    "action": "deferred",
                                    "reason": "legacy_owner_retired_requires_cordis_legacy",
                                    "owner_kind": row.owner_kind,
                                    "epoch": row.epoch,
                                    "state": row.state,
                                }
                                await _audit(db, NATIVE_MIGRATION_EVENT, details, actor="runtime")
                                logger.warning(
                                    "Native migration for %s deferred: legacy_owner_retired_requires_cordis_legacy",
                                    entry.domain,
                                )
                                receipts.append({
                                    "runtime_domain": entry.domain,
                                    "action": "deferred",
                                    "reason": "legacy_owner_retired_requires_cordis_legacy",
                                })
                                continue
                            if not _selected_by_profile(entry.domain):
                                if row.owner_kind == "cordis":
                                    logger.warning(
                                        "Native migration for %s deferred: coach_bundle_not_selected",
                                        entry.domain,
                                    )
                                    receipts.append({
                                        "runtime_domain": entry.domain,
                                        "action": "deferred",
                                        "reason": "coach_bundle_not_selected",
                                    })
                                continue
                            if not _proved_now(host, entry.domain, target="native"):
                                logger.warning(
                                    "Native migration for %s deferred: native_boot_proof_missing",
                                    entry.domain,
                                )
                                receipts.append({
                                    "runtime_domain": entry.domain,
                                    "action": "deferred",
                                    "reason": "native_boot_proof_missing",
                                })
                                continue
                            target_digest = _host_digest(host, entry.domain)
                            if (row.owner_kind, row.composition_digest, row.state) == ("native", target_digest, "ready"):
                                continue
                            prior = _checked_row(row).payload() | {"state": row.state}
                            await _move(db, entry.domain, "native", host)
                            current = (await inventory(db))[entry.domain]
                            details = {
                                "runtime_domain": entry.domain,
                                "prior": prior,
                                "target": "native",
                                "reason": "adr026_d3_native_host_migration",
                                "owner_kind": current.owner_kind,
                                "epoch": current.epoch,
                                "state": current.state,
                            }
                            await _audit(db, NATIVE_MIGRATION_EVENT, details, actor="runtime")
                            receipts.append({**details, "action": "migrated_to_native"})
                            continue
                        if row.owner_kind != "cordis":
                            continue
                        if await _retired_in(db):
                            details = {
                                "runtime_domain": entry.domain,
                                "action": "deferred",
                                "reason": "legacy_owner_retired_requires_cordis_legacy",
                                "owner_kind": row.owner_kind,
                                "epoch": row.epoch,
                                "state": row.state,
                            }
                            await _audit(db, NATIVE_MIGRATION_EVENT, details, actor="runtime")
                            logger.warning(
                                "Native migration for %s deferred: legacy_owner_retired_requires_cordis_legacy",
                                entry.domain,
                            )
                            receipts.append({
                                "runtime_domain": entry.domain,
                                "action": "deferred",
                                "reason": "legacy_owner_retired_requires_cordis_legacy",
                            })
                            continue
                        _check_dependencies(rows, entry.domain, "legacy")
                        prior = _checked_row(row).payload() | {"state": row.state}
                        await _move(db, entry.domain, "legacy", host)
                        current = (await inventory(db))[entry.domain]
                        details = {
                            "runtime_domain": entry.domain,
                            "prior": prior,
                            "target": "legacy",
                            "reason": "adr026_d3_native_host_migration",
                            "owner_kind": current.owner_kind,
                            "epoch": current.epoch,
                            "state": current.state,
                        }
                        await _audit(db, NATIVE_MIGRATION_EVENT, details, actor="runtime")
                        receipts.append({**details, "action": "migrated_to_native_python"})
        except CompositionBindingError as exc:
            logger.warning("Native migration for %s deferred: %s", entry.domain, exc.reason_code)
            receipts.append({"runtime_domain": entry.domain, "action": "deferred", "reason": exc.reason_code})
    return receipts


async def run_boot_cutover(host) -> list[dict]:
    """Forward-only default cutover for every registered domain, once per workspace.

    A marked Cordis domain is completed when it still awaits its boot proof, and a
    ready one whose stored digest differs from this boot's reviewed build is moved
    to that build's digest at a higher epoch, so status and turn bindings never
    name a stale composition.

    Under the ADR-026 D3 native Python + Rust host (#1622), Node.js Cordis is
    retired off the default boot path, so boot keeps Python-owned domains ready
    and safely migrates any upgraded ``owner_kind == 'cordis'`` rows back to
    Python-owned rows at a strictly higher epoch.
    """
    if _is_native_composition_host(host):
        return await migrate_cordis_rows_for_native_host(host)
    from src.db.engine import get_session
    from src.workspace.lifecycle import lifecycle_fence_marker
    try:
        _require_owner_lease()
    except CompositionBindingError as exc:
        return [{"runtime_domain": entry.domain, "action": "deferred", "reason": exc.reason_code}
                for entry in _MANIFEST]
    receipts = []
    for entry in _MANIFEST:
        if entry.domain == COACH_DOMAIN and not _selected_by_profile(entry.domain):
            continue
        try:
            with legacy_turns.quiesced(entry.domain), lifecycle_fence_marker():
                async with get_session() as db:
                    async with composition_writer(db):
                        rows = await inventory(db)
                        row = rows.get(entry.domain)
                        if row is None:
                            from .ownership import DOMAIN_INTRODUCTIONS, introduce_domain
                            if entry.domain not in DOMAIN_INTRODUCTIONS or not rows:
                                continue
                            # A domain introduced after this inventory existed (#1020) is seeded as
                            # its legacy owner in this same writer, then cut over like any other.
                            await introduce_domain(db, entry.domain)
                            rows = await inventory(db)
                            row = rows[entry.domain]
                        if any(rows.get(item) is None or rows[item].owner_kind != "cordis"
                               for item in entry.prerequisites):
                            continue
                        marked = entry.domain in await _cut_over_domains(db)
                        if marked:
                            # Sticky: a marked domain is only completed or refreshed, never re-cut from legacy.
                            if row.owner_kind != "cordis":
                                continue
                            built = _host_digest(host, entry.domain)
                            if row.state == "ready" and built in (None, row.composition_digest):
                                continue
                            action = "completed" if row.state != "ready" else "digest_refreshed"
                            prior = _checked_row(row).payload() | {"state": row.state}
                            before = (row.epoch, row.state, row.composition_digest)
                            await _move(db, entry.domain, "cordis", host)
                            current = (await inventory(db))[entry.domain]
                            if (current.epoch, current.state, current.composition_digest) == before:
                                # Nothing moved (e.g. the host is still down): no audit row and no
                                # "completed" label; the receipt says the domain is still waiting.
                                receipts.append({"runtime_domain": entry.domain, "action": "still_" + current.state,
                                                 "state": current.state, "epoch": current.epoch})
                                continue
                            if current.state != "ready":
                                # The row moved but is still not ready (e.g. re-blocked on a pending digest).
                                action = "reblocked"
                            # Audited in the same writer; not a cutover marker (the domain is already marked).
                            await _audit(db, BOOT_EVENT, {"runtime_domain": entry.domain, "prior": prior,
                                                          "target": "cordis", "reason": action,
                                                          "owner_kind": current.owner_kind, "epoch": current.epoch,
                                                          "state": current.state}, actor="runtime")
                            receipts.append({"runtime_domain": entry.domain, "action": action,
                                             "state": current.state, "epoch": current.epoch})
                            continue
                        if entry.domain in PROOF_GATED_DOMAINS and not _proved_now(host, entry.domain):
                            # #1025: the legacy owner runs the identical scheduler/dispatcher, so
                            # without this boot's proof the domain stays legacy and ready, unmarked;
                            # a later boot with a running reviewed child cuts it over.
                            receipts.append({"runtime_domain": entry.domain, "action": "deferred",
                                             "reason": "cordis_boot_proof_missing"})
                            continue
                        prior = _checked_row(row).payload() | {"state": row.state}
                        await _move(db, entry.domain, "cordis", host)
                        current = (await inventory(db))[entry.domain]
                        details = {"runtime_domain": entry.domain, "prior": prior, "target": "cordis",
                                   "reason": "default_cutover", "owner_kind": current.owner_kind,
                                   "epoch": current.epoch, "state": current.state}
                        await _audit(db, CUTOVER_EVENT, details, actor="runtime")
                        receipts.append({**details, "action": "cut_over"})
        except CompositionBindingError as exc:
            logger.warning("Cordis default cutover for %s deferred: %s", entry.domain, exc.reason_code)
            receipts.append({"runtime_domain": entry.domain, "action": "deferred", "reason": exc.reason_code})
    return receipts


# ---------------------------------------------------------------- retirement (#1211 R2/R3)

_retirement: dict = {"state": "pending", "reason": None, "domains": [], "backup_path": None, "unknown_path": None}


def legacy_retirement_status() -> dict:
    """This process's view of the retirement, for status and Settings."""
    return dict(_retirement, domains=list(_retirement["domains"]))


def _set_retirement(state: str, *, reason: str | None = None, domains=(), backup_path: str | None = None,
                    unknown_path: str | None = None) -> dict:
    """``unknown_path``: the workspace-relative entry a refused pre-retirement backup named, if any."""
    _retirement.update(state=state, reason=reason, domains=sorted(domains), backup_path=backup_path,
                       unknown_path=unknown_path)
    return legacy_retirement_status()


async def _retired_in(db) -> bool:
    from sqlalchemy import text
    from src.db.engine import LEGACY_RETIRED_SCHEMA
    return (await db.execute(text("PRAGMA user_version"))).scalar_one() >= LEGACY_RETIRED_SCHEMA


async def legacy_retired() -> bool:
    """Whether this workspace recorded the retirement (its forward-only schema marker)."""
    from src.db.engine import get_session
    async with get_session() as db:
        return await _retired_in(db)


async def _rolled_back_domains(db) -> list[str]:
    """Manifest domains an operator moved back to legacy: marked, and legacy-owned now."""
    rows = await inventory(db)
    marked = await _cut_over_domains(db)
    return [entry.domain for entry in _MANIFEST
            if entry.domain in marked and rows.get(entry.domain) is not None
            and rows[entry.domain].owner_kind == "legacy"]


async def _not_cut_over(db) -> list[str]:
    """Manifest domains the booted profile composes whose owner is not Cordis yet (blocked counts as moved)."""
    rows = await inventory(db)
    return [entry.domain for entry in _MANIFEST if _selected_by_profile(entry.domain)
            and (rows.get(entry.domain) is None or rows[entry.domain].owner_kind != "cordis")]


async def _last_retirement_backup(db) -> str | None:
    from sqlalchemy import select
    from src.db.models import AuditEvent
    raw = (await db.execute(select(AuditEvent.details_json).where(AuditEvent.event_type == RETIREMENT_EVENT)
                            .order_by(AuditEvent.created_at.desc()).limit(1))).scalar_one_or_none()
    try:
        return json.loads(raw or "{}").get("backup_path")
    except ValueError:
        return None


async def current_legacy_retirement() -> dict:
    """The retirement as status reports it: ``retired`` comes from the workspace itself, in any boot.

    A boot that never ran the retirement (management-only) or could not (no lease) still says
    ``retired`` on a retired workspace, so Settings never offers a rollback the server refuses.
    """
    status = legacy_retirement_status()
    if status["state"] in {"pending", "deferred"}:
        try:
            from src.db.engine import get_session
            async with get_session() as db:
                if await _retired_in(db):
                    return {"state": "retired", "reason": None, "domains": [],
                            "backup_path": await _last_retirement_backup(db), "unknown_path": None}
        except Exception:  # noqa: BLE001 - an unreadable workspace keeps this process's own view
            logger.warning("Legacy owner retirement status unreadable", exc_info=True)
    return status


def _discard(receipt: dict | None) -> None:
    """Remove this start's unused pre-retirement archive, so a waiting install does not pile one up per start."""
    archive = (receipt or {}).get("archive_path")
    if archive:
        from pathlib import Path
        try:
            Path(archive).unlink(missing_ok=True)
            logger.warning("Removed the unused pre-retirement backup %s (no retirement in this start)", archive)
        except OSError:
            logger.warning("Could not remove the unused pre-retirement backup %s", archive, exc_info=True)


async def prepare_legacy_retirement(backup, host) -> dict:
    """Before the boot cutover: decide whether this start may retire, and take its backup first (#1211 R2/R3).

    The backup is taken before this start moves any owner, so it holds the owners as the start found them.
    Returns ``{"state": ..., ...}`` for ``run_legacy_retirement``: ``retired``, ``deferred`` (no owner lease),
    ``refused`` (a domain rolled back to legacy), ``waiting`` (the tree is not running and domains are still
    legacy: no backup is taken), ``backup_failed``, or ``ready`` with the backup receipt.
    """
    from pathlib import Path
    from src.db.engine import get_session
    from src.workspace.production import runtime_workspace_owner_held
    async with get_session() as db:
        if await _retired_in(db):
            return {"state": "retired", "backup_path": await _last_retirement_backup(db)}
        if _is_native_composition_host(host):
            # ADR-026 D3 (#1622): Node Cordis is retired off the default path; keep Python-owned domains active.
            return {"state": "deferred", "reason": "native_python_rust_host_active"}
        if not runtime_workspace_owner_held():
            # A backup and a one-way schema change need the owner lease (the managed entry, production).
            return {"state": "deferred", "reason": "composition_owner_lease_missing"}
        rolled_back = await _rolled_back_domains(db)
        pending = await _not_cut_over(db)
    if rolled_back:
        return {"state": "refused", "reason": "legacy_retirement_domains_rolled_back", "domains": rolled_back}
    if pending and not getattr(host, "admitting", False):
        # No running tree can prove them in this start: nothing to retire, so no backup either.
        return {"state": "waiting", "reason": "legacy_retirement_domains_not_cut_over", "domains": pending}
    from src.db.engine import state_gate
    gate_failed_before = state_gate()[0] == "failed"
    try:
        receipt = await backup()
    except Exception as exc:  # noqa: BLE001 - any failed backup refuses the one-way step
        reason = getattr(exc, "reason_code", None) or "legacy_retirement_backup_failed"
        if state_gate()[0] == "failed" and not gate_failed_before:
            # The archive step ran but the state provider did not reopen: every session fails until a restart.
            reason = "state_maintenance_resume_failed"
        path = getattr(exc, "path", None)
        return {"state": "backup_failed", "reason": reason, **({"unknown_path": path} if path else {})}
    archive = (receipt or {}).get("archive_path")
    if (receipt or {}).get("status") != "created" or not archive or not Path(archive).is_file():
        return {"state": "backup_failed", "reason": "legacy_retirement_backup_unverified"}
    return {"state": "ready", "receipt": receipt}


async def run_legacy_retirement(prepared: dict, *, cutover_ran: bool) -> dict:
    """After the boot cutover: retire the legacy owner as a target, once per workspace (#1211 R2/R3).

    Only from ``ready`` (``prepare_legacy_retirement`` took a verified backup before the cutover), only when
    the cutover step itself ran, and only when, re-checked in one composition writer, no manifest domain is
    rolled back to legacy and every manifest domain the booted profile composes is Cordis-owned. Then it
    raises the SQLite ``user_version`` to ``LEGACY_RETIRED_SCHEMA`` and records one audit event naming the
    backup. Older releases refuse a workspace above their schema, so going back needs that backup. In
    every other case Seraph still starts, nothing changes, the status says why, the unused archive of
    this start is removed, and the next start tries again.
    """
    from sqlalchemy import text
    from src.db.engine import LEGACY_RETIRED_SCHEMA, get_session
    from src.workspace.lifecycle import lifecycle_fence_marker
    state = prepared["state"]
    if state == "retired":
        return _set_retirement("retired", backup_path=prepared.get("backup_path"))
    if state != "ready":
        if state in {"refused", "waiting"}:
            logger.warning("Legacy owner retirement %s: %s", state, ", ".join(prepared.get("domains", ())))
        return _set_retirement(state, reason=prepared.get("reason"), domains=prepared.get("domains", ()),
                               unknown_path=prepared.get("unknown_path"))
    receipt = prepared["receipt"]
    archive = receipt["archive_path"]
    if not cutover_ran:
        _discard(receipt)
        return _set_retirement("waiting", reason="legacy_retirement_cutover_failed")
    with lifecycle_fence_marker():
        async with get_session() as db:
            async with composition_writer(db):
                rolled_back = await _rolled_back_domains(db)
                pending = await _not_cut_over(db)
                if rolled_back or pending:
                    outcome = (("refused", "legacy_retirement_domains_rolled_back", rolled_back) if rolled_back
                               else ("waiting", "legacy_retirement_domains_not_cut_over", pending))
                else:
                    outcome = None
                    rows = await inventory(db)
                    await db.execute(text(f"PRAGMA user_version = {int(LEGACY_RETIRED_SCHEMA)}"))
                    await _audit(db, RETIREMENT_EVENT, {
                        "schema": LEGACY_RETIRED_SCHEMA, "backup_path": archive,
                        "backup_manifest_sha256": receipt.get("archive_manifest_sha256"),
                        "owners": {domain: {"owner_kind": row.owner_kind, "epoch": row.epoch, "state": row.state}
                                   for domain, row in sorted(rows.items())}}, actor="runtime")
    if outcome is not None:
        _discard(receipt)
        logger.warning("Legacy owner retirement %s: %s", outcome[0], ", ".join(outcome[2]))
        return _set_retirement(outcome[0], reason=outcome[1], domains=outcome[2])
    logger.warning("Legacy owner retired; the pre-retirement backup is %s", archive)
    return _set_retirement("retired", backup_path=archive)


__all__ = ["BOOT_EVENT", "FACADE_CUTOVER_DOMAINS", "LEGACY_LOOP_RETIRED_REASON", "LEGACY_RETIRED_REASON",
           "NATIVE_MIGRATION_EVENT", "current_legacy_retirement", "legacy_loop_retired_status",
           "migrate_cordis_rows_for_native_host", "prepare_legacy_retirement", "R1_DOMAINS", "RETIREMENT_EVENT",
           "legacy_retired", "legacy_retirement_status", "run_legacy_retirement", "CUTOVER_EVENT", "OPERATOR_EVENT",
           "PROOF_GATED_DOMAINS", "RECOVERY_EVENT", "CompositionDependency", "CutoverDomain",
           "cutover_manifest", "legacy_turns", "register_cutover_domain", "run_boot_cutover", "transition_domain"]
