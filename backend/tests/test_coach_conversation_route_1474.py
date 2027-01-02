"""Private Coach HTTP turns through Cordis and an intercepted own-server transport."""

from contextlib import asynccontextmanager
import json
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from config.settings import settings
from src.auth.ownership import enroll
from src.auth.service import authenticate_token, create_session
from src.model_fabric.remote_inference_admission import RemoteInferenceAdmissionBroker
from src.runtime_plugins import bridge, coach_seam as coach_runtime
from src.runtime_plugins.cutover import run_boot_cutover
from src.runtime_plugins.profiles import OPERATOR_PATCH_FILE, PATCH_SCHEMA, boot_profile, release_profile
from src.workflows.job_runtime import DurableJobRepository
from tests.support.accounting import accounting_db  # noqa:F401
from tests.support.application import serving_app
from tests.support.brokers import use_inference_broker
from tests.test_coach_journal import coach_owners  # noqa:F401
from tests.test_own_server_text_slot import OwnServer, no_real_network  # noqa:F401
from tests.test_own_server_verticals import own_server_text_slot


@asynccontextmanager
async def _native_coach_host(jobs):
    from src.db.engine import get_session
    from src.runtime_plugins.dispatch import NativeServiceDispatcher
    from src.runtime_plugins.native_host import NativeCompositionHost
    from src.runtime_plugins.ownership import seed_legacy_inventory_sync

    async with get_session() as db:
        await db.run_sync(lambda session: seed_legacy_inventory_sync(session.connection()))
    host = NativeCompositionHost(service_dispatch=NativeServiceDispatcher(jobs=jobs))
    try:
        snapshot = await host.start()
        assert snapshot["state"] == "ready", snapshot
        yield host
    finally:
        await host.stop()
        assert host.snapshot()["cleanup"]["process_reaped"] is True


async def test_coach_own_server_route_runs_once_and_confirms_exact_proposal(
    accounting_db, monkeypatch, no_real_network, real_process_sandbox_gate,
):
    broker = RemoteInferenceAdmissionBroker(durable_accounting=True)
    use_inference_broker(monkeypatch, broker)
    monkeypatch.setattr(settings, "operator_auth_allow_unauthenticated_tests", False)
    monkeypatch.setattr(settings, "operator_auth_secret", "fixture-only-coach-route")
    monkeypatch.setattr(settings, "operator_auth_secret_hash", "")
    token, operator = await create_session()
    await enroll(operator)
    operator = await authenticate_token(token, touch=False)
    jobs = DurableJobRepository()
    server = OwnServer()
    server.tool_calls = [[{
        "id": "tool-save-principle", "type": "function", "function": {
            "name": "save_principle",
            "arguments": json.dumps({"if_trigger": "meetings overrun", "then_action": "protect one hour"}),
        },
    }]]
    await own_server_text_slot(monkeypatch, jobs, server=server)
    patch = Path(settings.workspace_dir) / OPERATOR_PATCH_FILE
    patch.write_text(json.dumps({
        "schema": PATCH_SCHEMA, "rows": [{"id": "seraph.coach.v1#enabled", "value": True}],
    }))
    patch.chmod(0o600)
    profile = boot_profile()
    monkeypatch.setattr(coach_runtime, "state_gate", lambda: ("active", None))
    seam = coach_runtime.coach_seam
    try:
        async with _native_coach_host(jobs) as host:
            from src.runtime_plugins.cutover import transition_domain
            from src.runtime_plugins.trust import COACH_DOMAIN
            monkeypatch.setattr(bridge, "cordis_host", host)
            for domain in ("seraph.agent-presets.v1", "seraph.agent-loop.v1", COACH_DOMAIN):
                await transition_domain(domain, "native", host=host, actor="operator:test")
            await run_boot_cutover(host)
            await seam.attach(host, bundles=profile.profile.bundles, audit=False)
            try:
                assert seam.evaluate() is None, seam.status()
                async with AsyncClient(
                    transport=ASGITransport(app=serving_app()), base_url="http://test",
                    headers={"origin": "http://localhost:3001"},
                    cookies={settings.operator_auth_cookie_name: token},
                ) as client:
                    command = {
                        "thread_id": "private-coach-thread", "message_id": "first-message", "expected_revision": 0,
                        "text": "Turn this into a principle. When meetings overrun, I will protect one hour.",
                    }
                    status = await client.get("/api/coach/conversation/status")
                    assert status.json() == {"available": True, "reason": None, "privacy": "own_server"}, status.text
                    prefs_path = "/api/coach/evidence/settings/goals"
                    enabled = await client.put(prefs_path, json={"enabled": True})
                    assert enabled.status_code == 200 and enabled.json()["goals"] is True
                    response = await client.post("/api/coach/conversation/turns", json=command)
                    assert response.status_code == 200, response.text
                    result = response.json()
                    assert result["reply"] == "Would you like to keep this record?"
                    assert result["revision"] == 1
                    evidence = result["work_evidence"]
                    assert evidence["purpose"] == "principle_outcome"
                    assert [source["source"] for source in evidence["sources"]] == ["goals"]

                    assert response.headers["cache-control"] == "no-store"
                    posts = [request for request in server.requests if request.method == "POST"]
                    assert len(posts) == 1
                    sent = json.loads(posts[0].content)
                    assert sent["messages"][-1] == {"role": "user", "content": command["text"]}
                    assert "Active goals" not in repr(sent)
                    assert "Programme follow-through done" not in repr(sent)

                    assert {tool["function"]["name"] for tool in sent["tools"]} == {
                        "search_records", "save_pain", "save_issue", "save_principle", "save_decision", "save_self_image", "save_win",
                    }
                    assert sent["tool_choice"] == "auto" and sent["stream"] is False
                    assert (await client.post("/api/coach/conversation/turns", json=command)).json() == result
                    assert len([request for request in server.requests if request.method == "POST"]) == 1
                    proposal = result["proposal"]
                    assert proposal is not None
                    assert await seam.journal().list_records(operator) == []
                    confirmed = await client.post(
                        "/api/coach/conversation/proposals/" + proposal["proposal_id"] + "/confirm",
                        json={"confirmation_digest": proposal["confirmation_digest"]},
                    )
                    assert confirmed.status_code == 200 and confirmed.json()["record"]["confirmed"] == 0
                    disabled = await client.put(prefs_path, json={"enabled": False})
                    assert disabled.status_code == 200 and disabled.json()["goals"] is False
                    assert (await client.get("/api/coach/evidence")).json() == []
                    thread = await client.get("/api/coach/journal/threads/private-coach-thread")
                    assert thread.status_code == 200 and thread.headers["x-coach-thread-revision"] == "1"
                    message_parts = json.loads(thread.json()["messages"])[-1]["parts"]
                    assert message_parts[-1] == {
                        "type": "coach-record", "record_id": confirmed.json()["record"]["id"],
                    }
                    assert thread.json()["work_evidence"] == {"reply-first-message": evidence}
                    assert "And what else?" not in thread.text
                    assert command["text"] not in (await client.get("/api/sessions")).text
                    for message_id, text, intensity, record_type, confirmed_flag in (
                        ("direct-pain", "What hurt about missing the train.", 6, "pain", 1),
                        ("direct-rule", "If meetings overrun, then protect one hour.", None, "principle", 0),
                    ):
                        body = {
                            "thread_id": message_id, "message_id": message_id,
                            "expected_revision": 0, "text": text,
                        }
                        if intensity is not None:
                            body["pain_intensity"] = intensity
                        recorded = await client.post("/api/coach/conversation/turns", json=body)
                        assert recorded.status_code == 200, recorded.text
                        record_id = recorded.json()["record_id"]
                        assert record_id and recorded.json()["proposal"] is None
                        result_record = await client.get(f"/api/coach/journal/records/{record_id}")
                        assert result_record.json()["type"] == record_type
                        assert result_record.json()["confirmed"] == confirmed_flag
                        assert (await client.post("/api/coach/conversation/turns", json=body)).json() == recorded.json()
                    assert len([request for request in server.requests if request.method == "POST"]) == 1
            finally:
                await seam.detach()
    finally:
        release_profile()


async def test_coach_near_denied_before_the_existing_inference_transport(
    coach_owners, monkeypatch, real_process_sandbox_gate,
):
    from dataclasses import dataclass

    from src.coach.conversation import run_conversation
    from src.coach.conversation_contracts import CoachTurnInput
    from src.model_fabric.contracts import NEAR_TEE_PROVIDER_KIND
    from src.runtime_plugins.agent_turns import CordisTurn, TurnBlocked

    @dataclass(frozen=True)
    class NearOnly:
        allowed_provider_kinds: tuple[str, ...] = (NEAR_TEE_PROVIDER_KIND,)

    def unexpected_admission(*args, **kwargs):
        pytest.fail("unattested NEAR would admit a Coach turn")

    monkeypatch.setattr("src.coach.conversation.effective_workload_policy", lambda _path: NearOnly())
    monkeypatch.setattr(CordisTurn, "admit", unexpected_admission)
    with pytest.raises(TurnBlocked, match="coach_near_attestation_required"):
        await run_conversation(
            coach_owners[0], CoachTurnInput(thread_id="thread", message_id="turn", expected_revision=0, text="Private."),
        )


async def test_coach_near_refusal_reaches_the_operator_with_its_exact_reason_code(
    coach_owners, monkeypatch, real_process_sandbox_gate,
):
    """#1474: the cockpit keys its plain-language reason on this exact code."""
    from dataclasses import dataclass

    from src.model_fabric.contracts import NEAR_TEE_PROVIDER_KIND
    from src.runtime_plugins.agent_turns import CordisTurn

    @dataclass(frozen=True)
    class NearOnly:
        allowed_provider_kinds: tuple[str, ...] = (NEAR_TEE_PROVIDER_KIND,)

    def unexpected_admission(*args, **kwargs):
        pytest.fail("unattested NEAR would admit a Coach turn")

    monkeypatch.setattr("src.coach.conversation.effective_workload_policy", lambda _path: NearOnly())
    monkeypatch.setattr(CordisTurn, "admit", unexpected_admission)
    monkeypatch.setattr(settings, "operator_auth_secret", "fixture-only")
    async with AsyncClient(
        transport=ASGITransport(app=serving_app()), base_url="http://test",
        headers={"origin": "http://localhost:3001"},
        cookies={settings.operator_auth_cookie_name: "coach-test-token-0"},
    ) as client:
        status = await client.get("/api/coach/conversation/status")
        assert status.status_code == 200, status.text
        assert status.json() == {
            "available": False, "reason": "coach_near_attestation_required", "privacy": "unverified",
        }
        turn = await client.post("/api/coach/conversation/turns", json={
            "thread_id": "thread", "message_id": "turn", "expected_revision": 0, "text": "Private.",
        })
        assert turn.status_code == 503, turn.text
        assert turn.json() == {"detail": {"code": "coach_near_attestation_required"}}
