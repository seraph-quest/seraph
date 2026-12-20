"""Provider-free activation and a real managed off/on/off/on restart of Coach."""
from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import signal
import sqlite3

import httpx
import pytest
from sqlalchemy import text, update

from src.db.engine import get_session, set_state_gate
from src.db.models import RuntimeCompositionState

from src.runtime_plugins import profiles
from src.runtime_plugins.capability_seams import CapabilityUnavailable
from src.runtime_plugins.coach_seam import CoachSeam, coach_seam, require_current
from src.runtime_plugins.composition_dump import build_composition_dump
from src.runtime_plugins.cutover import _selected_by_profile
from src.runtime_plugins.trust import COACH_BUNDLE, COACH_DOMAIN
from tests.support import managed_entry_1210 as support
from tests.support.processes import spawned  # noqa: F401 - fixture

ROW = profiles.OPT_IN_BUNDLES[COACH_BUNDLE]


def _bundle(dump):
    return next(bundle for bundle in dump["bundles"] if bundle["bundle"] == COACH_BUNDLE)


def _compose(profile="local", *, rows=None, catalogue=None):
    return profiles.compose_profile(profile, deployment_environment="prod" if profile == "prod" else "development",
                                    local_no_login=False, operator_patch=rows, profiles=catalogue,
                                    connector_pins={})


@pytest.mark.parametrize("profile", tuple(profiles.PROFILES))
def test_coach_defaults_off_in_every_reviewed_profile(profile):
    composed = _compose(profile)
    assert COACH_BUNDLE not in composed.profile.bundles
    dump = build_composition_dump(None, inventory_state="unseeded", inventory_reason=None, cordis={},
                                  plugins=None, source="offline", profile=composed)
    coach = _bundle(dump)
    assert coach["kind"] == "opt_in" and coach["status"] == "not_selected"
    assert coach["opt_in"] == {"row_id": ROW, "enabled": False, "source": "default"}


@pytest.mark.parametrize("enabled", [False, True])
def test_reviewed_operator_boolean_is_the_only_opt_in(enabled):
    composed = _compose(rows=[{"id": ROW, "value": enabled}])
    assert (COACH_BUNDLE in composed.profile.bundles) is enabled
    assert composed.value(ROW) == (True, enabled)


@pytest.mark.parametrize(("values", "reason"), [([1], "patch_value_invalid"),
                                                (["true"], "patch_value_invalid"),
                                                ([True, False], "patch_row_duplicate")])
def test_opt_in_refuses_invalid_operator_rows(values, reason):
    with pytest.raises(profiles.CompositionProfileInvalid, match=reason):
        _compose(rows=[{"id": ROW, "value": value} for value in values])


def test_profile_cannot_set_an_opt_in():
    local = profiles.PROFILES["local"]
    with pytest.raises(profiles.CompositionProfileInvalid, match="patch_opt_in_operator_only"):
        _compose(catalogue={"local": replace(local, patch=({"id": ROW, "value": True},))})
    with pytest.raises(profiles.CompositionProfileInvalid, match="profile_opt_in_operator_only"):
        _compose(catalogue={"local": replace(local, bundles=(*local.bundles, COACH_BUNDLE))})


async def test_uncomposed_seam_refuses_before_reading_any_store():
    assert not _selected_by_profile(COACH_DOMAIN)
    # A missing transaction would fail immediately if the Coach path touched it.
    with pytest.raises(CapabilityUnavailable, match="coach_bundle_not_selected"):
        await require_current(None)


async def test_unavailable_state_provider_blocks_selected_seam(monkeypatch):
    composed = _compose(rows=[{"id": ROW, "value": True}])
    monkeypatch.setattr(profiles, "_booted", composed)
    seam = CoachSeam(COACH_DOMAIN, capability="Coach")
    status = await seam.attach(None, bundles=composed.profile.bundles, audit=False)
    assert status["reason"] == "coach_state_provider_unavailable"
    with pytest.raises(CapabilityUnavailable, match="coach_state_provider_unavailable"):
        seam.require()


def _select_coach(monkeypatch):
    composed = _compose(rows=[{"id": ROW, "value": True}])
    monkeypatch.setattr(profiles, "_booted", composed)
    return composed.profile.bundles


async def _coach_owner(*, epoch: int, digest: str) -> None:
    async with get_session() as session:
        await session.execute(update(RuntimeCompositionState)
                              .where(RuntimeCompositionState.runtime_domain == COACH_DOMAIN)
                              .values(owner_kind="cordis", state="ready", epoch=epoch, composition_digest=digest))
        await session.commit()


async def test_selected_coach_requires_live_proof_and_consistent_scope(db, monkeypatch):
    from tests.test_cordis_services_core import _boot_host
    from src.runtime_plugins.ownership import seed_legacy_inventory_sync

    bundles = _select_coach(monkeypatch)
    async with db.engine.begin() as conn:
        await conn.run_sync(seed_legacy_inventory_sync)
    await _coach_owner(epoch=2, digest="d" * 64)
    set_state_gate("active")
    for host in (None, _boot_host({COACH_DOMAIN: "e" * 64})):
        status = await coach_seam.attach(host, bundles=bundles, audit=False)
        assert status["reason"] == "coach_boot_proof_missing" and "legacy" not in status["recovery"]
        with pytest.raises(CapabilityUnavailable, match="coach_boot_proof_missing"):
            await require_current(None)
    status = await coach_seam.attach(_boot_host({COACH_DOMAIN: "d" * 64}),
                                     bundles=profiles.PROFILES["local"].bundles, audit=False)
    assert status["reason"] == "coach_selection_mismatch"


async def test_coach_canonical_transaction_rechecks_epoch_nonce_and_state(db, monkeypatch):
    from tests.test_cordis_services_core import _boot_host
    from src.runtime_plugins.ownership import seed_legacy_inventory_sync

    bundles = _select_coach(monkeypatch)
    async with db.engine.begin() as conn:
        await conn.run_sync(seed_legacy_inventory_sync)
        await conn.execute(text("CREATE TABLE test_future_coach_records (value TEXT NOT NULL)"))
    digest = "d" * 64
    await _coach_owner(epoch=2, digest=digest)
    set_state_gate("active")
    host = _boot_host({COACH_DOMAIN: digest})
    host.boot_nonce = "a" * 64
    status = await coach_seam.attach(host, bundles=bundles, audit=False)
    assert status["state"] == "active"
    async with get_session() as session:
        active = await require_current(session)
        assert (active.owner_kind, active.epoch, active.composition_digest) == ("cordis", 2, digest)
        await session.execute(text("INSERT INTO test_future_coach_records VALUES ('kept')"))
        await session.commit()
    async with get_session() as session:
        assert await require_current(session) == active
        assert (await session.execute(text("SELECT value FROM test_future_coach_records"))).scalar_one() == "kept"
    host.boot_nonce = "b" * 64
    with pytest.raises(CapabilityUnavailable, match="coach_boot_nonce_changed"):
        await require_current(None)
    host.boot_nonce = "a" * 64
    await _coach_owner(epoch=3, digest=digest)
    async with get_session() as session:
        with pytest.raises(CapabilityUnavailable, match="coach_owner_changed"):
            await require_current(session)
    set_state_gate("failed", "test_state_lost")
    with pytest.raises(CapabilityUnavailable, match="coach_state_provider_unavailable"):
        await require_current(None)


def _write_patch(path: Path, enabled: bool) -> None:
    path.write_text(json.dumps({"schema": profiles.PATCH_SCHEMA, "rows": [{"id": ROW, "value": enabled}]}))
    path.chmod(0o600)


def _get(client: httpx.Client, path: str) -> dict:
    response = client.get(path)
    assert response.status_code == 200, response.text
    return response.json()


def _coach_status(status):
    return next(seam for seam in status["capability_runtime"]["seams"] if seam["domain"] == COACH_DOMAIN)


def _owners(dump):
    return {row["runtime_domain"]: (row["owner_kind"], row["epoch"], row["owner_digest"])
            for bundle in dump["bundles"] for row in bundle["domains"]}


@pytest.mark.skipif(not support.AVAILABLE, reason="the reviewed Cordis package is not built here")
def test_retired_workspace_toggles_coach_only_on_managed_restart(tmp_path, spawned):  # noqa: F811
    base = tmp_path.resolve()
    workspace = base / "workspace"
    patch = workspace / profiles.OPERATOR_PATCH_FILE
    database = workspace / "seraph.db"
    retirement = base_owners = active_owner = None
    for boot, enabled in enumerate((False, True, False, True)):
        if boot:
            _write_patch(patch, enabled)
        backend = support.start(spawned, base, name=f"coach-{boot}")
        backend.wait_ready()
        origin = f"http://127.0.0.1:{backend.port}"
        with httpx.Client(base_url=origin, headers={"origin": origin}, trust_env=False, timeout=60) as client:
            status = _get(client, "/api/runtime/status")
            dump = _get(client, "/api/runtime/composition/dump")
            domain = _bundle(dump)["domains"][0]
            seam = _coach_status(status)
            others = _owners(dump)
            coach_owner = others.pop(COACH_DOMAIN)
            if boot == 0:
                retirement = status["legacy_retirement"]
                assert retirement["state"] == "retired", backend.text()[-4000:]
                assert coach_owner[:2] == ("legacy", 1)
                base_owners = others
                # Setting a file during the boot cannot activate a plugin or affect the live dump.
                _write_patch(patch, True)
                assert _bundle(_get(client, "/api/runtime/composition/dump"))["status"] == "not_selected"
            assert status["legacy_retirement"] == retirement
            assert others == base_owners
            assert _bundle(dump)["status"] == ("selected" if enabled else "not_selected")
            if enabled:
                assert seam["state"] == "active" and seam["owner_kind"] == "cordis"
                running = next(plugin for plugin in status["cordis_runtime"]["plugins"] if plugin["id"] == COACH_DOMAIN)
                assert running["state"] == "ready" and running["digest"] == coach_owner[2]
                assert domain["cordis_plugin"]["digest"] == coach_owner[2]
                if boot == 1:
                    active_owner = coach_owner
                    assert active_owner[:2] == ("cordis", 2)
                    # Provision an isolated future table while Coach is selected.
                    # The canonical transaction test above separately exercises the
                    # production admission boundary, without a test-only API route.
                    with closing(sqlite3.connect(database)) as conn:
                        conn.execute("CREATE TABLE test_future_coach_records (value TEXT NOT NULL)")
                        conn.execute("INSERT INTO test_future_coach_records VALUES (?)", ("kept",))
                        conn.commit()
            else:
                assert seam["reason"] == "coach_bundle_not_selected"
                assert domain["cordis_plugin"] is None
            if boot >= 1:
                assert coach_owner == active_owner
        backend.process.send_signal(signal.SIGTERM)
        assert backend.wait_exit() == 0, backend.text()[-4000:]
        with closing(sqlite3.connect(database)) as conn:
            assert conn.execute("PRAGMA user_version").fetchone() == (901,)
            if boot >= 1:
                assert conn.execute("SELECT value FROM test_future_coach_records").fetchall() == [("kept",)]
