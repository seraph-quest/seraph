"""#1019 production cutover on ``NativeCompositionHost`` (#1026): live operator
rollback and re-cutover, prerequisites, the owner lease, and the legacy-turn
drain gate. Real SQLite, real fenced owner transitions and the in-process
``NativeCompositionHost`` with zero Node/Cordis child spawns.
"""
from __future__ import annotations

import json

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from config.settings import RuntimeCompositionMode, settings
from src.runtime_plugins import bridge, native_host as native_host_module
from src.runtime_plugins.agent_turns import AGENT_LOOP_DOMAIN, chat_runtime_status
from src.runtime_plugins.bridge import CordisHost
from src.runtime_plugins.cutover import (
    OPERATOR_EVENT,
    R1_DOMAINS,
    LegacyTurnGate,
    legacy_turns,
    run_boot_cutover,
    transition_domain,
)
from src.runtime_plugins.guardian_turns import GUARDIAN_DOMAIN
from src.runtime_plugins.ownership import PRESETS_DOMAIN, CompositionBindingError
from src.workflows.job_runtime import DurableJobRepository
from tests.support.native_runtime import native_service_host, seed_composition_inventory
from tests.test_inference_accounting import accounting_db  # noqa: F401
from tests.test_research_native_vertical import real_auth  # noqa: F401

pytestmark = [pytest.mark.asyncio]


MANIFEST = [
    PRESETS_DOMAIN,
    AGENT_LOOP_DOMAIN,
    GUARDIAN_DOMAIN,
    "seraph.delegation.v1",
    "seraph.board-workers.v1",
    "seraph.scheduler.v1",
    "seraph.dispatch.v1",
]
DEFAULT_BOOT_MANIFEST = [
    *MANIFEST,
    "seraph.settings.v1",
    "seraph.http.v1",
    "seraph.websocket.v1",
    "seraph.browser.v1",
    "seraph.observer.v1",
    "seraph.channels.v1",
    "seraph.documents.v1",
    "seraph.sandbox.v1",
    "seraph.repository.v1",
    "seraph.external-adapters.v1",
    "seraph.mail.v1",
    "seraph.calendar.v1",
    "seraph.github.v1",
    "seraph.connectors.v1",
    *R1_DOMAINS,
]
OPERATOR_MANIFEST = [*DEFAULT_BOOT_MANIFEST[: -len(R1_DOMAINS)], "seraph.coach.v1", *R1_DOMAINS]


def _by_domain(receipts):
    return {receipt["runtime_domain"]: receipt for receipt in receipts}


async def _events(event_type):
    from src.db.engine import get_session
    from src.db.models import AuditEvent

    async with get_session() as db:
        return [
            json.loads(row)
            for row in (
                await db.execute(select(AuditEvent.details_json).where(AuditEvent.event_type == event_type))
            ).scalars()
        ]


async def test_rollback_is_sticky_and_re_cutover_takes_a_higher_epoch(accounting_db, real_auth):  # noqa: F811
    jobs = DurableJobRepository()
    async with native_service_host(jobs) as host:
        await transition_domain(PRESETS_DOMAIN, "native", host=host, actor="operator:test")
        cut_event = await transition_domain(AGENT_LOOP_DOMAIN, "native", host=host, actor="operator:test")
        cut = cut_event["epoch"]
        assert (await chat_runtime_status(host))["loop"] == "native.agent-loop.v1"
        rolled = await transition_domain(
            AGENT_LOOP_DOMAIN,
            "legacy",
            host=host,
            actor="operator:test",
            expected_epoch=cut,
        )
        assert (rolled["owner_kind"], rolled["state"]) == ("legacy", "ready") and rolled["epoch"] == cut + 1
        assert (await chat_runtime_status(host))["loop"] == "legacy.smolagents"
        # Boot never re-cuts a domain an operator moved.
        assert await run_boot_cutover(host) == []
        assert (await chat_runtime_status(host))["loop"] == "legacy.smolagents"
        again = await transition_domain(
            AGENT_LOOP_DOMAIN,
            "native",
            host=host,
            actor="operator:test",
            expected_epoch=cut + 1,
        )
        assert (again["owner_kind"], again["state"], again["epoch"]) == ("native", "ready", cut + 2)
        assert (await chat_runtime_status(host))["loop"] == "native.agent-loop.v1"
        with pytest.raises(CompositionBindingError) as stale:
            await transition_domain(
                AGENT_LOOP_DOMAIN,
                "legacy",
                host=host,
                actor="operator:test",
                expected_epoch=cut,
            )
        assert stale.value.reason_code == "composition_owner_changed"
        assert [event["target"] for event in await _events(OPERATOR_EVENT)] == [
            "native",
            "native",
            "legacy",
            "native",
        ]


async def test_a_transition_never_switches_under_a_live_legacy_turn(accounting_db, real_auth):  # noqa: F811
    jobs = DurableJobRepository()
    async with native_service_host(jobs) as host:
        await transition_domain(PRESETS_DOMAIN, "native", host=host, actor="operator:test")
        assert (await chat_runtime_status(host))["loop"] == "legacy.smolagents"
        legacy_turns.enter(AGENT_LOOP_DOMAIN)
        try:
            with pytest.raises(CompositionBindingError) as refused:
                await transition_domain(AGENT_LOOP_DOMAIN, "native", host=host, actor="operator:test")
            assert refused.value.reason_code == "composition_not_quiescent"
        finally:
            legacy_turns.leave(AGENT_LOOP_DOMAIN)
        assert (await chat_runtime_status(host))["loop"] == "legacy.smolagents"
        # While a transition runs, no new legacy turn starts.
        with legacy_turns.quiesced(AGENT_LOOP_DOMAIN):
            with pytest.raises(CompositionBindingError) as closed:
                legacy_turns.enter(AGENT_LOOP_DOMAIN)
            assert closed.value.reason_code == "composition_transition_in_progress"
        moved = await transition_domain(AGENT_LOOP_DOMAIN, "native", host=host, actor="operator:test")
        assert moved["owner_kind"] == "native" and moved["state"] == "ready"
        # Boot migration also defers while a legacy turn is live.
        from src.db.engine import get_session
        from src.db.models import RuntimeCompositionState
        from sqlalchemy import update

        async with get_session() as db:
            await db.execute(
                update(RuntimeCompositionState)
                .where(RuntimeCompositionState.runtime_domain == AGENT_LOOP_DOMAIN)
                .values(owner_kind="cordis", epoch=moved["epoch"] + 1)
            )
        legacy_turns.enter(AGENT_LOOP_DOMAIN)
        try:
            receipts = _by_domain(await run_boot_cutover(host))
        finally:
            legacy_turns.leave(AGENT_LOOP_DOMAIN)
        assert receipts[AGENT_LOOP_DOMAIN] == {
            "runtime_domain": AGENT_LOOP_DOMAIN,
            "action": "deferred",
            "reason": "composition_not_quiescent",
        }


async def test_operator_api_requires_auth_confirmation_and_a_manifest_domain(accounting_db, real_auth, monkeypatch):  # noqa: F811
    from dataclasses import replace

    from src.api import auth, runtime_composition
    from src.auth.middleware import OperatorAuthMiddleware

    jobs = DurableJobRepository()
    async with native_service_host(jobs) as host:
        monkeypatch.setattr(settings, "runtime_composition_mode", RuntimeCompositionMode.NATIVE)
        monkeypatch.setattr(bridge, "cordis_host", CordisHost(native_services=True))
        monkeypatch.setattr(native_host_module, "native_host", host)
        app = FastAPI()
        app.add_middleware(OperatorAuthMiddleware)
        app.include_router(auth.router, prefix="/api/auth")
        app.include_router(runtime_composition.router, prefix="/api")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"origin": "http://localhost:3001"},
        ) as client:
            path = "/api/runtime/composition/domains/" + AGENT_LOOP_DOMAIN + "/owner"
            body = {"target": "native", "expected_epoch": 1, "confirm_domain": AGENT_LOOP_DOMAIN}
            assert (await client.post(path, json=body)).status_code == 401
            assert (
                await client.post("/api/auth/login", json={"password": "research-vertical-private-secret"})
            ).status_code == 200
            no_origin = await client.post(path, json=body, headers={"origin": ""})
            assert no_origin.status_code == 403
            assert (await client.post(path, json={**body, "confirm_domain": "yes"})).status_code == 422
            # Every real domain is in the manifest or pinned; a name that is neither is unknown.
            unknown = await client.post(
                "/api/runtime/composition/domains/seraph.not-a-domain.v1/owner",
                json={**body, "confirm_domain": "seraph.not-a-domain.v1"},
            )
            assert unknown.status_code == 404
            stale = await client.post(path, json={**body, "expected_epoch": 7})
            assert stale.status_code == 409 and stale.json()["detail"]["code"] == "composition_owner_changed"
            # Chat needs its presets on native first.
            early = await client.post(path, json=body)
            assert early.status_code == 409 and early.json()["detail"]["code"] == "composition_prerequisite_not_native"
            presets = await client.post(
                "/api/runtime/composition/domains/" + PRESETS_DOMAIN + "/owner",
                json={"target": "native", "expected_epoch": 1, "confirm_domain": PRESETS_DOMAIN},
            )
            assert presets.status_code == 200, presets.text
            moved = await client.post(path, json=body)
            assert moved.status_code == 200, moved.text
            domains = _by_domain(moved.json()["domains"])
            assert list(domains) == OPERATOR_MANIFEST
            assert domains[AGENT_LOOP_DOMAIN] == {
                "runtime_domain": AGENT_LOOP_DOMAIN,
                "prerequisites": [PRESETS_DOMAIN],
                "owner_kind": "native",
                "epoch": 2,
                "state": "ready",
            }
            listed = await client.get("/api/runtime/composition/domains")
            assert _by_domain(listed.json()["domains"])[AGENT_LOOP_DOMAIN]["owner_kind"] == "native"
            # A Root whose ownership continuity is under recovery may read owners but not move them.
            stable = runtime_composition._operator
            monkeypatch.setattr(
                runtime_composition,
                "_operator",
                lambda request: replace(stable(request), ownership_continuity="rotated"),
            )
            recovering = await client.post(path, json={**body, "target": "legacy", "expected_epoch": 2})
            assert recovering.status_code == 403
            assert recovering.json()["detail"]["code"] == "operator_ownership_recovery_required"
            assert _by_domain((await client.get("/api/runtime/composition/domains")).json()["domains"])[
                AGENT_LOOP_DOMAIN
            ]["epoch"] == 2


def test_overlapping_quiesced_blocks_keep_the_gate_closed_until_the_last_one_ends():
    gate = LegacyTurnGate()
    first, second = gate.quiesced(AGENT_LOOP_DOMAIN), gate.quiesced(AGENT_LOOP_DOMAIN)
    first.__enter__()
    second.__enter__()
    # The first transition ends while the second still runs: the gate stays closed.
    first.__exit__(None, None, None)
    with pytest.raises(CompositionBindingError) as closed:
        gate.enter(AGENT_LOOP_DOMAIN)
    assert closed.value.reason_code == "composition_transition_in_progress"
    second.__exit__(None, None, None)
    gate.enter(AGENT_LOOP_DOMAIN)
    gate.leave(AGENT_LOOP_DOMAIN)
    # Nested blocks reopen only after the outer one exits.
    with gate.quiesced(AGENT_LOOP_DOMAIN):
        with gate.quiesced(AGENT_LOOP_DOMAIN):
            pass
        with pytest.raises(CompositionBindingError):
            gate.enter(AGENT_LOOP_DOMAIN)
    assert gate.closed == {}


async def test_production_transitions_require_the_runtime_owner_lease(accounting_db, real_auth, monkeypatch, tmp_path):  # noqa: F811
    from src.workspace import production
    from tests.test_workspace_production import _workspace

    jobs = DurableJobRepository()
    async with native_service_host(jobs) as host:
        monkeypatch.setattr(settings, "deployment_environment", "production")
        assert not production.runtime_workspace_owner_held()
        # Without the lease a production process moves nothing, at boot or live.
        assert await run_boot_cutover(host) == [
            {"runtime_domain": domain, "action": "deferred", "reason": "composition_owner_lease_missing"}
            for domain in OPERATOR_MANIFEST
        ]
        with pytest.raises(CompositionBindingError) as missing:
            await transition_domain(AGENT_LOOP_DOMAIN, "native", host=host, actor="operator:test")
        assert missing.value.reason_code == "composition_owner_lease_missing"
        assert (await chat_runtime_status(host))["loop"] == "legacy.smolagents"
        # The lifespan's lease (the real lock) admits boot and live transitions alike.
        with production.runtime_workspace_owner(_workspace(tmp_path)):
            assert production.runtime_workspace_owner_held()
            await transition_domain(PRESETS_DOMAIN, "native", host=host, actor="operator:test")
            cut = await transition_domain(AGENT_LOOP_DOMAIN, "native", host=host, actor="operator:test")
            assert (cut["owner_kind"], cut["state"]) == ("native", "ready")
            rolled = await transition_domain(
                AGENT_LOOP_DOMAIN,
                "legacy",
                host=host,
                actor="operator:test",
                expected_epoch=cut["epoch"],
            )
            assert rolled["owner_kind"] == "legacy"
        assert not production.runtime_workspace_owner_held()


async def test_transitions_enforce_prerequisites_and_dependents(accounting_db, real_auth, monkeypatch):  # noqa: F811
    from src.runtime_plugins import cutover

    dependent = "seraph.conversation.v1"
    monkeypatch.setattr(cutover, "_MANIFEST", [entry for entry in cutover._MANIFEST if entry.domain != dependent])
    cutover.register_cutover_domain(dependent, prerequisites=(AGENT_LOOP_DOMAIN,))
    jobs = DurableJobRepository()
    async with native_service_host(jobs) as host:
        # A dependent cannot move to native while its prerequisite is legacy.
        with pytest.raises(CompositionBindingError) as prerequisite:
            await transition_domain(dependent, "native", host=host, actor="operator:test")
        assert prerequisite.value.reason_code == "composition_prerequisite_not_native"
        await transition_domain(PRESETS_DOMAIN, "native", host=host, actor="operator:test")
        await transition_domain(AGENT_LOOP_DOMAIN, "native", host=host, actor="operator:test")
        moved = await transition_domain(dependent, "native", host=host, actor="operator:test")
        assert moved["owner_kind"] == "native"
        # The prerequisite cannot roll back under a native-owned dependent; the dependent first.
        with pytest.raises(CompositionBindingError) as dependent_owned:
            await transition_domain(AGENT_LOOP_DOMAIN, "legacy", host=host, actor="operator:test")
        assert dependent_owned.value.reason_code == "composition_dependent_cordis_owned"
        assert (await chat_runtime_status(host))["owner_kind"] == "native"
        await transition_domain(dependent, "legacy", host=host, actor="operator:test")
        rolled = await transition_domain(AGENT_LOOP_DOMAIN, "legacy", host=host, actor="operator:test")
        assert rolled["owner_kind"] == "legacy"


async def test_a_domain_the_profile_drops_moves_only_to_legacy(accounting_db, real_auth, monkeypatch):  # noqa: F811
    """#1210: under ``headless`` the host drops settings, so it cannot prove a boot for it."""
    from src.runtime_plugins import profiles

    domain, jobs = "seraph.settings.v1", DurableJobRepository()
    await seed_composition_inventory()
    async with native_service_host(jobs) as host:
        owned = await transition_domain(domain, "native", host=host, actor="operator:test")
        assert (owned["owner_kind"], owned["state"]) == ("native", "ready")
    headless = profiles.ComposedProfile(profiles.PROFILES["headless"], "explicit", (), False)
    monkeypatch.setattr(profiles, "_booted", headless)
    async with native_service_host(jobs) as host:
        assert domain not in {plugin["id"] for plugin in host._plugins}
        # A boot leaves the row it already has alone.
        assert domain not in _by_domain(await run_boot_cutover(host))
        with pytest.raises(CompositionBindingError) as refused:
            await transition_domain(domain, "native", host=host, actor="operator:test")
        assert refused.value.reason_code == "composition_bundle_not_selected"
        rolled = await transition_domain(
            domain,
            "legacy",
            host=host,
            actor="operator:test",
            expected_epoch=owned["epoch"],
        )
        assert (rolled["prior"]["state"], rolled["owner_kind"]) == ("ready", "legacy")
        # A domain the profile keeps still moves.
        await transition_domain("seraph.channels.v1", "native", host=host, actor="operator:test")


async def test_a_failed_production_startup_releases_the_owner_lease(monkeypatch, tmp_path):
    """The lifespan takes the workspace owner lease first; a startup failure after that releases it."""
    from src.runtime_plugins import application as app_module
    from src.runtime_plugins import worker as worker_module
    from src.workspace import production
    from tests.test_workspace_production import _workspace

    root = _workspace(tmp_path)
    monkeypatch.setattr(settings, "deployment_environment", "production")
    monkeypatch.setattr(settings, "workspace_dir", str(root))

    async def failing_init_db():
        assert production.runtime_workspace_owner_held()
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(worker_module, "init_db", failing_init_db)
    leases = []
    real_owner = production.runtime_workspace_owner

    def kept_owner(path):
        leases.append(real_owner(path))
        return leases[-1]

    monkeypatch.setattr(production, "runtime_workspace_owner", kept_owner)
    with pytest.raises(worker_module.ProviderActivationError) as failed:
        async with app_module.compose_application(FastAPI()):
            pass
    assert failed.value.reason_code == "state_init_db_failed"
    assert str(failed.value.__cause__) == "database unavailable"
    assert len(leases) == 1 and not production.runtime_workspace_owner_held()
    with real_owner(root):
        assert production.runtime_workspace_owner_held()
