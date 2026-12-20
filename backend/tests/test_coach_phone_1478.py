"""Private iPhone pairing scope and revocation without a live transport."""
import json

from httpx import ASGITransport, AsyncClient
import pytest

from config.settings import settings
from src.auth.coach_phone import (
    authenticate_coach_phone, coach_phone_route_allowed, is_coach_phone_transport,
    revoke_coach_phone,
)
from src.auth.service import AuthFailure
from src.extensions.paired_edge import create_pairing
from src.extensions.state import load_extension_state_payload
from src.runtime_plugins.coach_seam import coach_seam
from tests.support.application import serving_app
from tests.test_coach_journal import coach_owners


# These ASGI tests never launch agent processes. Exercise unpatched sandbox
# behavior if a future route reaches it, without the unrelated host probe.
pytestmark = pytest.mark.usefixtures("real_process_sandbox_gate")


@pytest.mark.parametrize(("scheme", "host", "peer", "accepted"), [
    ("https", "seraph.example.ts.net", "100.72.0.5", True),
    ("https", "seraph.example.ts.net", "fd7a:115c:a1e0::5", True),
    ("https", "seraph.example.ts.net", "127.0.0.1", False),
    ("https", "seraph.example.ts.net", "192.168.1.3", False),
    ("https", "seraph.example.ts.net", "203.0.113.1", False),
    ("https", "seraph.example.ts.net.invalid", "100.72.0.5", False),
    ("http", "seraph.example.ts.net", "100.72.0.5", False),
])
def test_tailnet_transport_requires_https_and_a_tailnet_peer(scheme, host, peer, accepted):
    assert is_coach_phone_transport(scheme=scheme, host=host, peer=peer) is accepted


@pytest.mark.parametrize(("method", "path"), [
    ("GET", "/api/settings"),
    ("POST", "/api/nodes/pairings/coach-phone"),
    ("POST", "/api/observer/captures"),
    ("POST", "/api/coach/journal/import-keel"),
    ("POST", "/api/coach/journal/records/example/delete"),
    ("POST", "/api/coach/journal/checkins/morning/ack"),
    ("PUT", "/api/coach/journal/threads/quoted"),
    ("GET", "/api/coach/journal/records/example/evil"),
    ("GET", "/api/coachish/journal/records"),
])
def test_pairing_does_not_grant_an_http_prefix(method, path):
    assert not coach_phone_route_allowed(method, path)


async def test_phone_pair_via_settings_and_revoke_live_journal_authority(coach_owners, monkeypatch, tmp_path):
    operator, _ = coach_owners
    host = "seraph.example.ts.net"
    origin = f"https://{host}"
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    monkeypatch.setattr(settings, "operator_auth_secret", "fixture-only")
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", host)
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", origin)
    transport = ASGITransport(app=serving_app(), client=("100.72.0.10", 12000))
    async with AsyncClient(
        transport=transport, base_url=origin, headers={"origin": origin},
        cookies={settings.operator_auth_cookie_name: "coach-test-token-0"},
    ) as cockpit:
        created = await cockpit.post("/api/nodes/pairings/coach-phone", json={"label": "Personal iPhone"})
        assert created.status_code == 200, created.text
        assert created.headers["cache-control"] == "no-store"
        pair = created.json()
        listing = await cockpit.get("/api/nodes/pairings/coach-phone")
        assert listing.json() == {"pairings": [{
            "pairing_id": pair["pairing_id"], "label": "Personal iPhone", "revoked": False,
        }]}
        assert pair["credential"] not in str(load_extension_state_payload())
        headers = {"x-seraph-coach-pairing": pair["pairing_id"], "authorization": f"Bearer {pair['credential']}"}
        async with AsyncClient(transport=transport, base_url=origin, headers=headers) as phone:
            records = await phone.get("/api/coach/journal/records")
            assert records.status_code == 200 and records.json() == []
            assert (await phone.post("/api/coach/journal/activity", json={"exercise": "quiet_room"})).status_code == 200
            assert (await phone.get("/api/settings")).status_code == 403
            assert (await phone.post("/api/coach/journal/import-keel", content=b"secret")).status_code == 403
            assert (await phone.get("/api/coach/journal/records", headers={"origin": origin})).status_code == 403

            daemon_payload = load_extension_state_payload()
            _, daemon_secret, _ = await create_pairing(
                daemon_payload,
                extension_id="seraph.test-daemon", reference="nodes/device.yaml", name="daemon",
                device_id="desktop-1", pairing_id="daemon-pairing",
                owner_principal_id=operator.principal.principal_id,
                expected_revision=daemon_payload["revision"],
            )
            rejected = await phone.get(
                "/api/coach/journal/records", headers={"authorization": f"Bearer {daemon_secret}"},
            )
            assert rejected.status_code == 401
            admitted = await authenticate_coach_phone(pair["pairing_id"], pair["credential"])
            result = await cockpit.post(f"/api/nodes/pairings/coach-phone/{pair['pairing_id']}/revoke")
            assert result.status_code == 200 and result.json()["revoked"] is True
            refusal = await phone.get("/api/coach/journal/records")
            assert refusal.status_code == 401
            assert refusal.json()["detail"]["code"] == "coach_phone_pairing_revoked"
            # Already-admitted work must revalidate inside the canonical writer.
            with pytest.raises(AuthFailure, match="coach_phone_pairing_revoked"):
                await coach_seam.journal().list_records(admitted)
            assert (await revoke_coach_phone(operator, pair["pairing_id"]))["revoked"] is True


# ── Scope, Coach-off, audit and cross-device check-ins (#1478) ──────────────

_HOST = "seraph.example.ts.net"
_ORIGIN = f"https://{_HOST}"
_TAILNET_PEER = ("100.72.0.10", 12000)


def _tailnet_settings(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    monkeypatch.setattr(settings, "operator_auth_secret", "fixture-only")
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", _HOST)
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", _ORIGIN)


def _cockpit(transport, token="coach-test-token-0"):
    return AsyncClient(
        transport=transport, base_url=_ORIGIN, headers={"origin": _ORIGIN},
        cookies={settings.operator_auth_cookie_name: token},
    )


def _phone(transport, pair):
    return AsyncClient(transport=transport, base_url=_ORIGIN, headers={
        "x-seraph-coach-pairing": pair["pairing_id"], "authorization": f"Bearer {pair['credential']}",
    })


def _sample_path(template: str) -> str:
    """A concrete request path for one mounted route template."""
    import re

    return re.sub(r"\{([a-z_]+)(?::[a-z]+)?\}", lambda m: "morning" if m.group(1) == "kind" else "sample-1", template)


def _mounted_http_routes(app):
    from fastapi.routing import APIRoute

    for route in app.router.routes:
        if isinstance(route, APIRoute):
            for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
                yield method, route


def test_phone_scope_is_exactly_the_listed_mounted_coach_routes():
    from starlette.routing import Match

    from src.auth.coach_phone import COACH_PHONE_ROUTES, MOBILE_SERAPH_ROUTES, PHONE_ALLOWED_ROUTES

    app = serving_app()
    mounted = list(_mounted_http_routes(app))
    templates = {(method, route.path) for method, route in mounted}
    # Every listed phone route is a real mounted Seraph/Coach route: no phantom grants.
    assert set(PHONE_ALLOWED_ROUTES) <= templates
    assert len(set(PHONE_ALLOWED_ROUTES)) == len(PHONE_ALLOWED_ROUTES)
    assert all(path.startswith("/api/coach/") for _, path in COACH_PHONE_ROUTES)
    assert all(path.startswith(("/api/voice/", "/api/sessions")) for _, path in MOBILE_SERAPH_ROUTES)
    allowed = []
    for method, route in mounted:
        path = _sample_path(route.path)
        if coach_phone_route_allowed(method, path):
            allowed.append((method, route.path))
            # The admitted path dispatches to exactly the listed route, never a sibling.
            scope = {"type": "http", "method": method, "path": path, "root_path": "", "headers": []}
            first = next(
                candidate for candidate in app.router.routes
                if candidate.matches(scope)[0] is Match.FULL
            )
            assert first is route, (method, path)
    assert sorted(allowed) == sorted(PHONE_ALLOWED_ROUTES)
    # Neither pairing management nor any other node, settings or Coach route is in scope.
    for method, path in (
        ("GET", "/api/nodes/pairings/coach-phone"),
        ("POST", "/api/nodes/pairings/coach-phone/pairing-" + "0" * 32 + "/revoke"),
        ("GET", "/api/nodes/pairings"),
        ("POST", "/api/coach/journal/records"),
        ("PUT", "/api/coach/journal/checkins/preferences"),
        ("GET", "/api/coach/journal/trash"),
        ("GET", "/api/coach/evidence"),
        ("POST", "/api/coach/journal/checkins/weekly/answer"),
        ("DELETE", "/api/sessions/sample-1"),
    ):
        assert not coach_phone_route_allowed(method, path), (method, path)


async def test_a_phone_pairing_is_refused_on_every_other_route(coach_owners, monkeypatch, tmp_path):
    from src.auth.coach_phone import PHONE_ALLOWED_ROUTES

    _tailnet_settings(monkeypatch, tmp_path)
    app = serving_app()
    transport = ASGITransport(app=app, client=_TAILNET_PEER)
    async with _cockpit(transport) as cockpit:
        pair = (await cockpit.post("/api/nodes/pairings/coach-phone", json={"label": "iPhone"})).json()
        async with _phone(transport, pair) as phone:
            refused = 0
            for method, route in _mounted_http_routes(app):
                if (method, route.path) in PHONE_ALLOWED_ROUTES:
                    continue
                response = await phone.request(method, _sample_path(route.path))
                assert response.status_code == 403, (method, route.path, response.text)
                assert response.json()["detail"]["code"] == "coach_phone_scope_forbidden"
                refused += 1
            assert refused > 100
            # The pairing still works for its own scope after the sweep.
            assert (await phone.get("/api/coach/journal/records")).status_code == 200
            assert (await phone.get("/api/sessions")).status_code == 200


async def test_phone_credential_is_not_a_session_or_a_daemon_credential(coach_owners, monkeypatch, tmp_path):
    _tailnet_settings(monkeypatch, tmp_path)
    transport = ASGITransport(app=serving_app(), client=_TAILNET_PEER)
    async with _cockpit(transport) as cockpit:
        pair = (await cockpit.post("/api/nodes/pairings/coach-phone", json={"label": "iPhone"})).json()
    secret = pair["credential"]
    async with AsyncClient(transport=transport, base_url=_ORIGIN) as anonymous:
        # Without its pairing header the credential is just an unknown token.
        for path in ("/api/coach/journal/records", "/api/settings"):
            as_bearer = await anonymous.get(path, headers={"authorization": f"Bearer {secret}", "origin": _ORIGIN})
            assert as_bearer.status_code == 401, as_bearer.text
            as_cookie = await anonymous.get(path, headers={
                "origin": _ORIGIN, "cookie": f"{settings.operator_auth_cookie_name}={secret}",
            })
            assert as_cookie.status_code == 401, as_cookie.text
        # Another pairing's id with this credential, or a cookie next to the pairing, is refused.
        other = "pairing-" + "1" * 32
        wrong = await anonymous.get("/api/coach/journal/records", headers={
            "x-seraph-coach-pairing": other, "authorization": f"Bearer {secret}",
        })
        assert wrong.status_code == 401
        mixed = await anonymous.get("/api/coach/journal/records", headers={
            "x-seraph-coach-pairing": pair["pairing_id"], "authorization": f"Bearer {secret}",
            "cookie": f"{settings.operator_auth_cookie_name}=coach-test-token-0",
        })
        assert mixed.status_code == 403 and mixed.json()["detail"]["code"] == "coach_phone_transport_denied"
    # Outside the tailnet, or over plain HTTP, the same pairing is refused.
    for peer, base in ((("192.168.1.20", 1), _ORIGIN), ((("100.72.0.10", 1)), f"http://{_HOST}")):
        outside = ASGITransport(app=serving_app(), client=peer)
        async with AsyncClient(transport=outside, base_url=base, headers={
            "x-seraph-coach-pairing": pair["pairing_id"], "authorization": f"Bearer {secret}",
        }) as phone:
            refused = await phone.get("/api/coach/journal/records")
            assert refused.status_code == 403 and refused.json()["detail"]["code"] == "coach_phone_transport_denied"


async def test_pairing_and_revocation_are_audited_without_the_secret(coach_owners, monkeypatch, tmp_path):
    from sqlalchemy import select

    from src.db.engine import get_session
    from src.db.models import AuditEvent

    operator, _ = coach_owners
    _tailnet_settings(monkeypatch, tmp_path)
    transport = ASGITransport(app=serving_app(), client=_TAILNET_PEER)
    async with _cockpit(transport) as cockpit:
        pair = (await cockpit.post("/api/nodes/pairings/coach-phone", json={"label": "Personal iPhone"})).json()
        async with _phone(transport, pair) as phone:
            assert (await phone.get("/api/coach/journal/records")).status_code == 200
            revoked = await cockpit.post(f"/api/nodes/pairings/coach-phone/{pair['pairing_id']}/revoke")
            assert revoked.status_code == 200 and revoked.json()["revoked"] is True
            # Revocation applies to the very next request.
            refusal = await phone.get("/api/coach/journal/records")
            assert refusal.status_code == 401
            assert refusal.json()["detail"]["code"] == "coach_phone_pairing_revoked"
        # Revoking again is idempotent and adds no second record.
        again = await cockpit.post(f"/api/nodes/pairings/coach-phone/{pair['pairing_id']}/revoke")
        assert again.status_code == 200 and again.json()["revoked"] is True
    async with get_session() as db:
        events = (await db.execute(
            select(AuditEvent).where(AuditEvent.event_type.like("coach_phone_%")).order_by(AuditEvent.created_at)
        )).scalars().all()
    assert [event.event_type for event in events] == ["coach_phone_paired", "coach_phone_revoked"]
    for event in events:
        assert event.actor == operator.principal.principal_id
        assert json.loads(event.details_json) == {"pairing_id": pair["pairing_id"], "scope": "coach.use"}
        assert pair["credential"] not in event.details_json and "Personal" not in event.details_json


async def test_coach_off_fails_closed_before_any_phone_authentication(coach_owners, monkeypatch, tmp_path):
    from src.auth import coach_phone

    _tailnet_settings(monkeypatch, tmp_path)
    transport = ASGITransport(app=serving_app(), client=_TAILNET_PEER)
    async with _cockpit(transport) as cockpit:
        pair = (await cockpit.post("/api/nodes/pairings/coach-phone", json={"label": "iPhone"})).json()
        async with _phone(transport, pair) as phone:
            assert (await phone.get("/api/coach/journal/rhythm")).status_code == 200

            original_authenticate = coach_phone.authenticate_coach_phone

            async def must_not_authenticate(*_args, **_kwargs):
                raise AssertionError("a phone pairing was read while Coach was off")

            monkeypatch.setattr(coach_phone, "authenticate_coach_phone", must_not_authenticate)
            monkeypatch.setattr(coach_seam, "_journal_attached", False)
            from src.auth.coach_phone import COACH_PHONE_ROUTES
            for method, template in COACH_PHONE_ROUTES:
                response = await phone.request(method, _sample_path(template))
                assert response.status_code == 503, (method, template, response.text)
                assert pair["pairing_id"] not in response.text
            # No new pairing without Coach, but a lost phone can still be seen and cut off.
            assert (await cockpit.post("/api/nodes/pairings/coach-phone", json={"label": "iPhone"})).status_code == 503
            listing = await cockpit.get("/api/nodes/pairings/coach-phone")
            assert listing.status_code == 200
            assert listing.json() == {"pairings": [{"pairing_id": pair["pairing_id"], "label": "iPhone", "revoked": False}]}
            revoked = await cockpit.post(f"/api/nodes/pairings/coach-phone/{pair['pairing_id']}/revoke")
            assert revoked.status_code == 200 and revoked.json()["revoked"] is True
            assert (await cockpit.get("/api/nodes/pairings/coach-phone")).json()["pairings"][0]["revoked"] is True
            # Coach back on: the revocation made while it was off holds.
            monkeypatch.setattr(coach_seam, "_journal_attached", True)
            monkeypatch.setattr(coach_phone, "authenticate_coach_phone", original_authenticate)
            refused = await phone.get("/api/coach/journal/rhythm")
            assert refused.status_code == 401 and refused.json()["detail"]["code"] == "coach_phone_pairing_revoked"


async def test_a_phone_answer_stops_that_days_cockpit_and_desktop_checkin(coach_owners, monkeypatch, tmp_path):
    from datetime import UTC, datetime, time

    from src.coach.checkins import CheckinKind
    from src.coach.journal_contracts import CheckinPreferences
    from src.db.engine import get_session
    from src.db.models import RuntimeCompositionState
    from src.observer.manager import context_manager
    from src.observer.native_notification_queue import native_notification_queue
    from src.runtime_plugins.lifecycle import Activation, _TICK
    from src.runtime_plugins.ownership import DOMAIN_PROVIDERS, SCHEDULER_DOMAIN, legacy_composition_digest
    from tests.support.clock import use_fake_clock

    operator, _ = coach_owners
    _tailnet_settings(monkeypatch, tmp_path)
    monkeypatch.setattr(settings, "user_timezone", "UTC")
    monkeypatch.setattr(context_manager, "held_presence_available", lambda: True)
    journal = coach_seam.journal()
    await journal.set_checkin_preferences(operator, CheckinPreferences(morning=time(8), evening=None))
    activation = Activation(
        SCHEDULER_DOMAIN, "legacy", 1, legacy_composition_digest(SCHEDULER_DOMAIN), None, "test",
    )
    async with get_session() as db:
        db.add(RuntimeCompositionState(
            runtime_domain=SCHEDULER_DOMAIN, owner_kind=activation.owner_kind, epoch=activation.epoch,
            composition_digest=activation.composition_digest, state="ready", provider=DOMAIN_PROVIDERS[SCHEDULER_DOMAIN],
        ))

    async def stage():
        token = _TICK.set(activation)
        try:
            await coach_seam.journal().stage_held_checkins()
        finally:
            _TICK.reset(token)

    principal = operator.principal.principal_id
    scope = {"owner_principal_id": principal, "operator_session_id": operator.session_id}
    desktop = {"coach_device_id": "desktop-1", "coach_pairing_id": "pair-1"}
    transport = ASGITransport(app=serving_app(), client=_TAILNET_PEER)
    async with _cockpit(transport) as cockpit:
        pair = (await cockpit.post("/api/nodes/pairings/coach-phone", json={"label": "iPhone"})).json()
        async with _phone(transport, pair) as phone:
            with use_fake_clock(start=datetime(2026, 12, 10, 8, 5, tzinfo=UTC).timestamp()) as clock:
                await stage()
                before = await phone.get("/api/coach/journal/checkins/morning/answer")
                assert before.status_code == 200
                assert before.json() == {"kind": "morning", "day": "2026-12-10", "answered": False}
                answered = await phone.post("/api/coach/journal/checkins/morning/answer")
                assert answered.status_code == 200 and answered.json()["answered"] is True
                # The cockpit sees the phone's answer and is never handed that day's check-in.
                seen = await cockpit.get("/api/coach/journal/checkins/morning/answer")
                assert seen.json() == {"kind": "morning", "day": "2026-12-10", "answered": True}
                assert await journal.reserve_held_checkin(operator) is None
                context_manager.record_coach_paired_input(principal, "desktop-1", "pair-1", active_window="Mail", present=True)
                await journal.offer_native_checkin(operator, device_id="desktop-1", pairing_id="pair-1")
                assert await native_notification_queue.claim_next(worker_id="desktop", **desktop, **scope) is None
                # A later stage of the same day stays answered; the phone's repeat answer is idempotent.
                await stage()
                assert await journal.reserve_held_checkin(operator) is None
                assert (await phone.post("/api/coach/journal/checkins/morning/answer")).json()["answered"] is True

                # Control: the next, unanswered day is delivered once, to the cockpit.
                clock.advance(24 * 3600)
                await stage()
                marker = await journal.reserve_held_checkin(operator)
                assert marker is not None and marker.kind == CheckinKind.morning
                assert marker.day.isoformat() == "2026-12-11"
                assert (await phone.get("/api/coach/journal/checkins/morning/answer")).json()["answered"] is False


async def _end_root_by_elapsed_time(session_id: str) -> None:
    """Put a root login past both its idle and absolute expiry.

    Login expiry reads the wall clock (``datetime.now`` in ``src.auth.service``),
    not the clock seam, so the persisted expiry instants are moved into the past.
    """
    from datetime import UTC, datetime

    from src.db.engine import get_session
    from src.db.models import OperatorSession

    async with get_session() as db:
        root = await db.get(OperatorSession, session_id)
        root.idle_expires_at = datetime(2000, 1, 1, tzinfo=UTC)
        root.absolute_expires_at = datetime(2000, 1, 2, tzinfo=UTC)
        db.add(root)


async def test_elapsed_time_never_ends_a_phone_pairing(coach_owners, monkeypatch, tmp_path):
    from src.db.engine import get_session
    from src.db.models import OperatorSession

    operator, _ = coach_owners
    _tailnet_settings(monkeypatch, tmp_path)
    transport = ASGITransport(app=serving_app(), client=_TAILNET_PEER)
    async with _cockpit(transport) as cockpit:
        pair = (await cockpit.post("/api/nodes/pairings/coach-phone", json={"label": "iPhone"})).json()
        async with _phone(transport, pair) as phone:
            assert (await phone.post("/api/coach/journal/activity", json={"exercise": "quiet_room"})).status_code == 200
            await _end_root_by_elapsed_time(operator.session_id)
            # The browser login that paired the phone has idled out and passed its absolute age;
            # the browser's next request records that expiry on the login row...
            assert (await cockpit.get("/api/coach/journal/records")).status_code == 401
            async with get_session() as db:
                assert (await db.get(OperatorSession, operator.session_id)).revoked_at is not None
            # ...and the phone still reads and writes the same journal.
            records = await phone.get("/api/coach/journal/records")
            assert records.status_code == 200, records.text
            answered = await phone.post("/api/coach/journal/checkins/evening/answer")
            assert answered.status_code == 200 and answered.json()["answered"] is True
            activity = await phone.get("/api/coach/journal/activity", params={"start": "2000-01-01", "end": "2100-01-01"})
            # The check-in answer also logs its own exercise, as in the cockpit.
            assert sorted(item["exercise"] for item in activity.json()) == ["evening", "quiet_room"]

            # A later login of the same operator sees the pairing and can revoke it.
            token = "coach-test-token-relogin"
            await _later_login(operator, token)
            async with _cockpit(transport, token) as later:
                listing = await later.get("/api/nodes/pairings/coach-phone")
                assert listing.status_code == 200, listing.text
                assert [item["pairing_id"] for item in listing.json()["pairings"]] == [pair["pairing_id"]]
                revoked = await later.post(f"/api/nodes/pairings/coach-phone/{pair['pairing_id']}/revoke")
                assert revoked.status_code == 200 and revoked.json()["revoked"] is True
            refused = await phone.get("/api/coach/journal/records")
            assert refused.status_code == 401
            assert refused.json()["detail"]["code"] == "coach_phone_pairing_revoked"


async def test_another_operator_cannot_list_or_revoke_a_phone(coach_owners, monkeypatch, tmp_path):
    _tailnet_settings(monkeypatch, tmp_path)
    transport = ASGITransport(app=serving_app(), client=_TAILNET_PEER)
    async with _cockpit(transport) as cockpit, _cockpit(transport, "coach-test-token-1") as other:
        pair = (await cockpit.post("/api/nodes/pairings/coach-phone", json={"label": "iPhone"})).json()
        assert (await other.get("/api/nodes/pairings/coach-phone")).json() == {"pairings": []}
        denied = await other.post(f"/api/nodes/pairings/coach-phone/{pair['pairing_id']}/revoke")
        assert denied.status_code == 404
        async with _phone(transport, pair) as phone:
            assert (await phone.get("/api/coach/journal/records")).status_code == 200


async def _later_login(operator, token: str):
    """A new cockpit login of the same operator identity, as signing in again creates."""
    import hashlib
    from datetime import UTC, datetime

    from src.auth.service import authenticate_token
    from src.db.engine import get_session
    from src.db.models import OperatorSession

    async with get_session() as db:
        db.add(OperatorSession(
            operator_identity_id=operator.operator_identity_id,
            token_hash=hashlib.sha256(token.encode()).hexdigest(),
            idle_expires_at=datetime(2099, 1, 1, tzinfo=UTC),
            absolute_expires_at=datetime(2099, 1, 1, tzinfo=UTC),
        ))
    return await authenticate_token(token, touch=False)


@pytest.mark.parametrize("expired_first", [False, True])
async def test_signing_out_of_the_cockpit_never_ends_a_phone_pairing(
    coach_owners, monkeypatch, tmp_path, expired_first,
):
    from src.auth.service import revoke_session
    from src.db.engine import get_session
    from src.db.models import OperatorSession

    operator, _ = coach_owners
    _tailnet_settings(monkeypatch, tmp_path)
    transport = ASGITransport(app=serving_app(), client=_TAILNET_PEER)
    async with _cockpit(transport) as cockpit:
        pair = (await cockpit.post("/api/nodes/pairings/coach-phone", json={"label": "iPhone"})).json()
        async with _phone(transport, pair) as phone:
            assert (await phone.get("/api/coach/journal/records")).status_code == 200
            admitted = await authenticate_coach_phone(pair["pairing_id"], pair["credential"])
            if expired_first:
                await _end_root_by_elapsed_time(operator.session_id)
                assert (await cockpit.get("/api/coach/journal/records")).status_code == 401
            await revoke_session(operator.session_id)
            assert (await cockpit.get("/api/coach/journal/records")).status_code == 401
            async with get_session() as db:
                assert (await db.get(OperatorSession, operator.session_id)).revoked_at is not None
            # The cockpit is signed out; the phone stays paired and keeps working.
            records = await phone.get("/api/coach/journal/records")
            assert records.status_code == 200, records.text
            assert (await phone.post("/api/coach/journal/activity", json={"exercise": "quiet_room"})).status_code == 200
            # Work admitted before the sign-out still passes the writer's pairing recheck.
            assert await coach_seam.journal().list_records(admitted) == []


async def test_revoking_the_operator_identity_ends_a_phone_pairing_after_its_login_expired(
    coach_owners, monkeypatch, tmp_path,
):
    from src.auth.ownership import revoke_identity

    operator, _ = coach_owners
    _tailnet_settings(monkeypatch, tmp_path)
    transport = ASGITransport(app=serving_app(), client=_TAILNET_PEER)
    async with _cockpit(transport) as cockpit:
        pair = (await cockpit.post("/api/nodes/pairings/coach-phone", json={"label": "iPhone"})).json()
        async with _phone(transport, pair) as phone:
            await _end_root_by_elapsed_time(operator.session_id)
            assert (await cockpit.get("/api/coach/journal/records")).status_code == 401
            assert (await phone.get("/api/coach/journal/records")).status_code == 200
            admitted = await authenticate_coach_phone(pair["pairing_id"], pair["credential"])
            await revoke_identity(await _later_login(operator, "coach-test-token-identity"))
            refused = await phone.get("/api/coach/journal/records")
            assert refused.status_code == 401
            assert refused.json()["detail"]["code"] == "coach_phone_owner_revoked"
            with pytest.raises(AuthFailure, match="coach_phone_owner_revoked"):
                await coach_seam.journal().list_records(admitted)


async def test_changing_the_sign_in_secret_ends_a_phone_pairing(coach_owners, monkeypatch, tmp_path):
    from src.extensions.state import extension_state_entry

    _tailnet_settings(monkeypatch, tmp_path)
    transport = ASGITransport(app=serving_app(), client=_TAILNET_PEER)
    async with _cockpit(transport) as cockpit:
        pair = (await cockpit.post("/api/nodes/pairings/coach-phone", json={"label": "iPhone"})).json()
        payload = load_extension_state_payload()
        entry = extension_state_entry(payload, "seraph.coach-phone", create=False)["node_pairings"]
        stored = next(item for item in entry.values() if item.get("pairing_id") == pair["pairing_id"])
        # Saved once, with its owner identity and a keyed digest (never the secret itself).
        assert stored["owner_identity_id"] and len(stored["owner_sign_in_digest"]) == 64
        assert "fixture-only" not in json.dumps(payload)
        async with _phone(transport, pair) as phone:
            assert (await phone.get("/api/coach/journal/records")).status_code == 200
            admitted = await authenticate_coach_phone(pair["pairing_id"], pair["credential"])
            monkeypatch.setattr(settings, "operator_auth_secret", "fixture-only-changed")
            refused = await phone.get("/api/coach/journal/records")
            assert refused.status_code == 401
            assert refused.json()["detail"]["code"] == "coach_phone_sign_in_changed"
            with pytest.raises(AuthFailure, match="coach_phone_sign_in_changed"):
                await coach_seam.journal().list_records(admitted)
            # The cockpit login is not tied to the secret's digest and still lists the phone.
            assert [item["pairing_id"] for item in (await cockpit.get("/api/nodes/pairings/coach-phone")).json()[
                "pairings"]] == [pair["pairing_id"]]


async def test_a_phone_turns_authority_survives_the_login_ending_only_with_its_proof(
    coach_owners, monkeypatch, tmp_path,
):
    """M1: every native step rechecks the phone proof the turn's declared authority carries."""
    from dataclasses import replace
    from types import SimpleNamespace

    from fastapi import HTTPException
    from starlette.responses import Response

    from src.api.nodes import _require_coach_pairing_operator
    from src.auth.coach_phone import coach_phone_authority
    from src.auth.ownership import _current_root, reauthenticate_operator
    from src.db.engine import get_session
    from src.runtime_plugins.agent_turns import TurnBlocked, _token_bound
    from src.runtime_plugins.dispatch import NativeServiceBlocked, current_operator_root

    operator, _ = coach_owners
    _tailnet_settings(monkeypatch, tmp_path)
    transport = ASGITransport(app=serving_app(), client=_TAILNET_PEER)
    async with _cockpit(transport) as cockpit:
        pair = (await cockpit.post("/api/nodes/pairings/coach-phone", json={"label": "iPhone"})).json()
        admitted = await authenticate_coach_phone(pair["pairing_id"], pair["credential"])
        grants = sorted(str(getattr(grant, "value", grant)) for grant in admitted.principal.grants)
        base = {"principal": admitted.principal.principal_id, "owner_kind": "user",
                "session_id": admitted.session_id, "grants": grants}
        phone_authority = {**base, **coach_phone_authority(admitted)}
        assert set(phone_authority["coach_phone"]) == {"pairing_id", "generation", "pairing_ref", "vault_binding"}
        # Stored as admitted: no field of the proof is redacted by the durable job store.
        from src.workflows.job_runtime import _safe_durable_authority
        assert _safe_durable_authority(phone_authority) == phone_authority
        # A browser operator never carries a proof.
        assert coach_phone_authority(operator) == {}
        run = SimpleNamespace(owner_principal_id=admitted.principal.principal_id,
                              operator_session_id=admitted.session_id, session_id=admitted.session_id)

        await _end_root_by_elapsed_time(operator.session_id)
        assert (await cockpit.get("/api/coach/journal/records")).status_code == 401
        async with get_session() as db:
            # The phone turn's start and each native step pass on the proof alone...
            await current_operator_root(db, run, phone_authority)
            await _current_root(db, admitted)
            assert (await reauthenticate_operator(db, admitted)).session_id == admitted.session_id
            # ...while the same authority without it (a browser turn) is refused.
            with pytest.raises(NativeServiceBlocked, match="native_original_root_inactive"):
                await current_operator_root(db, run, base)
            forged = {**phone_authority, "coach_phone": {**phone_authority["coach_phone"], "generation": 99}}
            with pytest.raises(NativeServiceBlocked, match="native_original_root_inactive"):
                await current_operator_root(db, run, forged)
            with pytest.raises(AuthFailure):
                await _current_root(db, operator)
        assert await _token_bound(admitted) is admitted
        # A browser (WebSocket-shaped, no bearer hash) operator on the ended login is refused.
        with pytest.raises(TurnBlocked, match="native_original_root_inactive"):
            await _token_bound(replace(operator, _token_hash=None))
        # A phone operator can never manage phone pairings, even past the route list.
        request = SimpleNamespace(state=SimpleNamespace(operator=admitted))
        with pytest.raises(HTTPException) as denied:
            _require_coach_pairing_operator(request, Response())
        assert denied.value.status_code == 403

        later = await _later_login(operator, "coach-test-token-turn")
        async with _cockpit(transport, "coach-test-token-turn") as relogin:
            assert (await relogin.post(f"/api/nodes/pairings/coach-phone/{pair['pairing_id']}/revoke")).status_code == 200
        assert later.operator_identity_id == operator.operator_identity_id
        async with get_session() as db:
            with pytest.raises(NativeServiceBlocked, match="native_original_root_inactive"):
                await current_operator_root(db, run, phone_authority)
