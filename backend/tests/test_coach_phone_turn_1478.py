"""A paired iPhone runs a private Coach turn end to end (#1478).

Same own-server vehicle as the cockpit route test (#1474): the inference
transport is intercepted in process and no model is ever called.
"""

import json
from pathlib import Path

from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from config.settings import settings
from src.auth.coach_phone import authenticate_coach_phone, pair_coach_phone
from src.auth.ownership import enroll
from src.auth.service import authenticate_token, create_session
from src.model_fabric.remote_inference_admission import RemoteInferenceAdmissionBroker
from src.runtime_plugins import bridge, coach_seam as coach_runtime
from src.runtime_plugins.cutover import run_boot_cutover
from src.runtime_plugins.profiles import OPERATOR_PATCH_FILE, PATCH_SCHEMA, boot_profile, release_profile
from src.workflows.job_runtime import DurableJobRepository
from tests.cordis_research import needs_cordis, research_host
from tests.support.accounting import accounting_db  # noqa:F401
from tests.support.application import serving_app
from tests.support.brokers import use_inference_broker
from tests.test_own_server_text_slot import OwnServer, no_real_network  # noqa:F401
from tests.test_own_server_verticals import own_server_text_slot

_HOST = "seraph.example.ts.net"
_ORIGIN = f"https://{_HOST}"


async def _end_login_by_elapsed_time(session_id: str) -> None:
    """Put the pairing's cockpit login past its idle and absolute expiry (auth reads the wall clock)."""
    from datetime import UTC, datetime

    from src.db.engine import get_session
    from src.db.models import OperatorSession

    async with get_session() as db:
        root = await db.get(OperatorSession, session_id)
        root.idle_expires_at = datetime(2000, 1, 1, tzinfo=UTC)
        root.absolute_expires_at = datetime(2000, 1, 2, tzinfo=UTC)
        db.add(root)


@needs_cordis
async def test_paired_phone_runs_and_confirms_a_private_coach_turn(
    accounting_db, monkeypatch, no_real_network, real_process_sandbox_gate,
):
    broker = RemoteInferenceAdmissionBroker(durable_accounting=True)
    use_inference_broker(monkeypatch, broker)
    monkeypatch.setattr(settings, "operator_auth_allow_unauthenticated_tests", False)
    monkeypatch.setattr(settings, "operator_auth_secret", "fixture-only-coach-phone-turn")
    monkeypatch.setattr(settings, "operator_auth_secret_hash", "")
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", _HOST)
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", _ORIGIN)
    token, operator = await create_session()
    await enroll(operator)
    operator = await authenticate_token(token, touch=False)
    jobs = DurableJobRepository()
    server = OwnServer()
    server.tool_calls = [[{
        "id": "tool-save-principle", "type": "function", "function": {
            "name": "save_principle",
            "arguments": json.dumps({"if_trigger": "the train is late", "then_action": "call ahead"}),
        },
    }]]
    await own_server_text_slot(monkeypatch, jobs, server=server)
    patch = Path(settings.workspace_dir) / OPERATOR_PATCH_FILE
    patch.write_text(json.dumps({
        "schema": PATCH_SCHEMA, "rows": [{"id": "seraph.coach.v1#enabled", "value": True}],
    }))
    patch.chmod(0o600)
    from src.runtime_plugins.tree_channel import SpawnedTree

    class TestManagedCoachTree(SpawnedTree):
        async def open_session(self, argv, *, cwd, env):
            program = (
                'import {serveTree} from "./dist/src/bootstrap.js"; '
                'await serveTree(process.stdin, process.stdout);'
            )
            return await super().open_session((argv[0], "--input-type=module", "-e", program), cwd=cwd, env=env)

    monkeypatch.setattr(bridge, "inherited_channel", TestManagedCoachTree)
    profile = boot_profile()
    monkeypatch.setattr(coach_runtime, "state_gate", lambda: ("active", None))
    seam = coach_runtime.coach_seam
    try:
        async with research_host(jobs) as host:
            monkeypatch.setattr(bridge, "cordis_host", host)
            await run_boot_cutover(host)
            await seam.attach(host, bundles=profile.profile.bundles, audit=False)
            try:
                assert seam.evaluate() is None, seam.status()
                pair = await pair_coach_phone(operator, "iPhone")
                transport = ASGITransport(app=serving_app(), client=("100.72.0.10", 12000))
                command = {
                    "thread_id": "phone-thread", "message_id": "phone-first", "expected_revision": 0,
                    "text": "When the train is late, I will call ahead.",
                }
                # The cockpit login that paired the phone expires, and the browser's next
                # request writes that expiry back to the login row. A browser turn is refused.
                await _end_login_by_elapsed_time(operator.session_id)
                async with AsyncClient(transport=transport, base_url=_ORIGIN, headers={"origin": _ORIGIN},
                                       cookies={settings.operator_auth_cookie_name: token}) as cockpit:
                    browser = await cockpit.post("/api/coach/conversation/turns", json=command)
                    assert browser.status_code == 401, browser.text
                    assert (await cockpit.post("/api/coach/conversation/turns", json=command)).status_code == 401
                from src.db.engine import get_session
                from src.db.models import OperatorSession, WorkflowRunState
                async with get_session() as db:
                    assert (await db.get(OperatorSession, operator.session_id)).revoked_at is not None
                assert server.requests == []
                async with AsyncClient(transport=transport, base_url=_ORIGIN, headers={
                    "x-seraph-coach-pairing": pair["pairing_id"], "authorization": f"Bearer {pair['credential']}",
                }) as phone:
                    status = await phone.get("/api/coach/conversation/status")
                    assert status.json() == {"available": True, "reason": None, "privacy": "own_server"}, status.text
                    # The phone's turn runs on its pairing proof: its start and every native step.
                    response = await phone.post("/api/coach/conversation/turns", json=command)
                    assert response.status_code == 200, response.text
                    result = response.json()
                    assert result["thread_id"] == "phone-thread" and result["revision"] == 1
                    assert response.headers["cache-control"] == "no-store"
                    # A retried phone send replays the settled turn: one inference request in all.
                    assert (await phone.post("/api/coach/conversation/turns", json=command)).json() == result
                    assert len([request for request in server.requests if request.method == "POST"]) == 1
                    proposal = result["proposal"]
                    assert proposal is not None
                    confirmed = await phone.post(
                        "/api/coach/conversation/proposals/" + proposal["proposal_id"] + "/confirm",
                        json={"confirmation_digest": proposal["confirmation_digest"]},
                    )
                    assert confirmed.status_code == 200, confirmed.text
                    record = confirmed.json()["record"]
                    thread = await phone.get("/api/coach/journal/threads/phone-thread")
                    assert thread.status_code == 200 and thread.headers["x-coach-thread-revision"] == "1"
                    # The phone's turn and draft are the operator's own Coach data, and the
                    # phone sees the draft it can keep.
                    phone_operator = await authenticate_coach_phone(pair["pairing_id"], pair["credential"])
                    drafts = await seam.journal().list_records(phone_operator, drafts_only=True)
                    assert [view.record.id for view in drafts] == [record["id"]]
                    listed = await phone.get("/api/coach/journal/records", params={"drafts_only": "true"})
                    assert [view["record"]["id"] for view in listed.json()] == [record["id"]]
                    kept = await phone.post(
                        f"/api/coach/journal/records/{record['id']}/keep",
                        json={"revision": listed.json()[0]["revision"]},
                    )
                    assert kept.status_code == 200 and kept.json()["confirmed"] == 1, kept.text
                    # Every job of the phone turn (the turn, its sequencer steps and its model call) carries the proof.
                    async with get_session() as db:
                        runs = (await db.execute(select(WorkflowRunState).where(
                            WorkflowRunState.owner_principal_id == operator.principal.principal_id))).scalars().all()
                    authorities = [json.loads(run.declared_authority_json or "{}") for run in runs
                                   if run.run_identity.startswith(("cordis-turn:", "cordis-svc:", "inference:"))]
                    assert authorities and all(
                        item.get("coach_phone", {}).get("pairing_id") == pair["pairing_id"] for item in authorities)
                    # Non-allowlisted general routes stay closed to the same pairing
                    # (#1624 opened GET /api/sessions for paired iPhone voice).
                    assert (await phone.get("/api/goals")).status_code == 403
                    assert (await phone.delete("/api/sessions/phone-thread")).status_code == 403
            finally:
                await seam.detach()
    finally:
        release_profile()
