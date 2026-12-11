"""Private iPhone pairing scope and revocation without a live transport."""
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
from tests.test_coach_keel_import import coach_owners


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
