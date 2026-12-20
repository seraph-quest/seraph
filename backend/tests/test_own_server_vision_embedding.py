"""ADR-040 PR 4: vision and embedding slots on the operator's own server.

Provider-free: every own-server request is answered by an httpx MockTransport
that only accepts the pinned test address, every name lookup goes through an
injected resolver, and any real DNS lookup or real network transport fails
the test (fixtures from the PR 2 text-slot suite). No NEAR, Hangar or other
model server is ever contacted.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from uuid import uuid4

import pytest

from src.model_fabric.configuration import (
    OwnServerSetup,
    OwnServerSlot,
    own_server_profile_for_slot,
)
from tests.test_near_tee_vision_slot import _png, analysis_json
from tests.model_fabric_support import keyless_openrouter, model_fabric_workspace  # noqa: F401
from tests.test_own_server_text_slot import (  # noqa: F401  (fixtures)
    ADDRESS,
    BASE_URL,
    HOST,
    MODEL,
    OwnServer,
    _bind,
    _json,
    _ready,
    _rows,
    isolated_broker,
    no_real_network,
    slot_payload,
)


DIMENSION = 3
ANALYSIS_SCHEMA_NAME = "seraph_screenshot_analysis_v1"


class SlotServer(OwnServer):
    """The PR 2 fake server, also answering ``/embeddings`` and image requests."""

    def __init__(self):
        super().__init__()
        self.dimension = DIMENSION
        self.structured_ok = True
        self.vision_answer = analysis_json("Editing on your own server.")

    def handler(self, request):
        path = request.url.raw_path.decode()
        if self.mode == "ok" and request.method == "POST" and path == "/v1/embeddings":
            self.requests.append(request)
            assert request.url.host in self.allowed, request.url.host
            body = json.loads(request.content)
            inputs = body["input"] if isinstance(body["input"], list) else [body["input"]]
            data = [{"object": "embedding", "index": index,
                "embedding": [1.0 + index] + [0.5] * (self.dimension - 1)} for index in range(len(inputs))]
            return _json({"object": "list", "model": self.response_model, "data": data})
        if self.mode == "ok" and request.method == "POST" and path == "/v1/chat/completions":
            body = json.loads(request.content)
            content = body["messages"][0]["content"]
            if isinstance(content, list):
                self.requests.append(request)
                assert request.url.host in self.allowed, request.url.host
                response_format = body.get("response_format")
                if response_format and response_format["json_schema"]["name"] != ANALYSIS_SCHEMA_NAME:
                    text = '{"ok": true}' if self.structured_ok else "Sure! ok is true."
                elif content[0]["text"] == "Reply with the single word: ready":
                    text = "ready"
                else:
                    text = self.vision_answer
                return _json({"id": "v1", "model": self.response_model, "choices": [{"index": 0,
                    "finish_reason": "stop", "message": {"role": "assistant", "content": text}}]})
        return super().handler(request)

    def posts(self, path):
        return [request for request in self.requests if request.method == "POST"
            and request.url.raw_path.decode() == path]


@pytest.fixture(autouse=True)
def reset_vector_state():
    from src.memory.near_embedding_reindex import _reset_reindex_state
    from src.memory.vector_store import _reset_vector_store_state
    _reset_vector_store_state()
    _reset_reindex_state()
    yield
    _reset_vector_store_state()
    _reset_reindex_state()


def _slot(**changes):
    values = dict(model_id=MODEL, max_input_tokens=32768, max_output_tokens=2048, enabled=True)
    values.update(changes)
    return OwnServerSlot(**values)


# ── Pure contract checks ─────────────────────────────────────────


def test_profiles_and_test_bodies_are_per_slot():
    from src.model_fabric.near_tee_embeddings import EMBEDDING_CANARY_TEXT
    from src.model_fabric.own_server import own_server_test_body
    setup = OwnServerSetup(base_url=BASE_URL, slot_providers={"vision": "own_server", "embedding": "own_server"},
        slots={"vision": _slot(temperature=0.2), "embedding": _slot(max_batch_size=4)})
    embedding = own_server_profile_for_slot("embedding", setup.slots["embedding"], setup)
    vision = own_server_profile_for_slot("vision", setup.slots["vision"], setup)
    assert embedding.id == "own_server.embedding" and "embedding" in embedding.capabilities
    controls = embedding.options["_seraph_own_server"]
    assert controls["max_batch_size"] == 4 and controls["temperature"] is None
    assert vision.id == "own_server.vision" and {"vision", "structured_output"} <= set(vision.capabilities)
    assert own_server_test_body(embedding, max_tokens=16, capability="embedding") == {"model": MODEL,
        "input": EMBEDDING_CANARY_TEXT}
    seen = own_server_test_body(vision, max_tokens=16, capability="vision")
    assert seen["messages"][0]["content"][0]["text"] == "Reply with the single word: ready"
    assert seen["messages"][0]["content"][1]["type"] == "image_url" and "response_format" not in seen
    assert seen["reasoning_effort"] == "none"
    structured = own_server_test_body(vision, max_tokens=64, capability="structured_output")
    assert structured["response_format"]["type"] == "json_schema"
    assert structured["response_format"]["json_schema"]["strict"] is True
    assert structured["reasoning_effort"] == "none"


def test_embedding_vectors_record_the_model_and_check_shape():
    from src.model_fabric.own_server import own_server_embedding_vectors
    payload = {"model": "/models/embed.gguf", "data": [{"index": 1, "embedding": [0.0, 2.0]},
        {"index": 0, "embedding": [3.0, 4.0]}]}
    vectors, failure, response_model = own_server_embedding_vectors(payload, model=MODEL, expected_count=2,
        dimension=2)
    assert failure is None and response_model == "/models/embed.gguf"
    assert vectors == [[0.6, 0.8], [0.0, 1.0]]
    assert own_server_embedding_vectors(payload, model=MODEL, expected_count=2, dimension=3)[1] == (
        "own_server_embedding_dimension_mismatch")
    assert own_server_embedding_vectors(payload, model=MODEL, expected_count=3, dimension=2)[1] == (
        "own_server_embedding_count_mismatch")
    assert own_server_embedding_vectors({"data": []}, model=MODEL, expected_count=1, dimension=None)[1] is not None


# ── Settings, Test, dispatch: real vault/accounting/witness ─────


async def _add_slots(client, payload, *, embedding=True, vision=False, batch=2):
    providers, slots = {}, {}
    if embedding:
        providers["embedding"] = "own_server"
        slots["embedding"] = slot_payload(max_output_tokens=1, max_batch_size=batch)
    if vision:
        providers["vision"] = "own_server"
        slots["vision"] = slot_payload(max_input_tokens=16384)
    saved = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": payload["egress_revision"],
        "own_server": {"base_url": BASE_URL, "slot_providers": providers, "slots": slots}})
    assert saved.status_code == 200, saved.text
    return saved.json()


async def _test(client, slot, capability):
    response = await client.post("/api/settings/model-fabric/canary", json={"profile_id": f"own_server.{slot}",
        "capability": capability, "timeout_seconds": 40})
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_embedding_slot_waits_for_its_test_then_dispatches_at_zero_cost(client, model_fabric_workspace,
        keyless_openrouter, monkeypatch, isolated_broker):
    from src.approval.runtime import reset_runtime_context
    from src.memory.embedder import (
        EmbeddingConfigurationError, EmbeddingResponseError, embed_batch_own_server, embedding_metadata,
    )

    server = SlotServer()
    monkeypatch.setattr("tests.test_own_server_text_slot.OwnServer", lambda: server)
    server, operator, payload = await _ready(client, monkeypatch)
    payload = await _add_slots(client, payload)
    slot = payload["own_server"]["slots"]["embedding"]
    assert slot["status"] == "blocked" and slot["reason_code"] == "own_server_embedding_test_required"
    assert slot["test_required"] is True and slot["test"] is None and slot["consent_current"] is True
    assert slot["max_batch_size"] == 2

    tokens = _bind(operator)
    try:
        # No Test: blocked before any contact, no namespace.
        assert await asyncio.to_thread(embedding_metadata) is None
        with pytest.raises(EmbeddingConfigurationError) as raised:
            await asyncio.to_thread(embed_batch_own_server, ["alpha"], principal=operator.principal)
        assert raised.value.reason_code == "own_server_embedding_test_required"
        assert server.posts("/v1/embeddings") == []

        # The Test embeds one fixed text and records the measured dimension.
        result = await _test(client, "embedding", "embedding")
        assert result["outcome"] == "passed", result
        assert result["own_server_test"]["dimension"] == DIMENSION
        assert "vectors have 3 numbers" in result["own_server_test"]["message"]
        (probe,) = server.posts("/v1/embeddings")
        assert probe.url.host == ADDRESS and probe.headers["host"].startswith(HOST)
        from src.model_fabric.near_tee_embeddings import EMBEDDING_CANARY_TEXT
        assert json.loads(probe.content) == {"model": MODEL, "input": EMBEDDING_CANARY_TEXT}
        status = (await client.get("/api/settings/model-fabric")).json()["own_server"]["slots"]["embedding"]
        assert status["status"] == "ready" and status["test"]["dimension"] == DIMENSION, status
        assert status["test_required"] is False

        metadata = await asyncio.to_thread(embedding_metadata)
        assert metadata.provider == "own_server:r1" and metadata.model == MODEL and metadata.dimension == DIMENSION
        vectors, cost, used = await asyncio.to_thread(embed_batch_own_server, ["alpha", "beta"],
            principal=operator.principal)
        assert cost == 0 and used == metadata and len(vectors) == 2 and all(len(v) == DIMENSION for v in vectors)
        sent = server.posts("/v1/embeddings")[-1]
        body = json.loads(sent.content)
        assert body["model"] == MODEL and body["input"] == ["alpha", "beta"]
        assert sent.url.host == ADDRESS
        snapshot, rows = await _rows("memory_embedding")
        assert len(rows) == 1 and rows[0]["state"] == "settled" and rows[0]["actual_cost_microusd"] == 0
        assert rows[0]["profile_id"] == "own_server.embedding" and snapshot["unpriced_requests"] == 0

        # Over the batch bound: refused before contact.
        before = len(server.requests)
        with pytest.raises(EmbeddingConfigurationError, match="own_server_embedding_batch_too_large"):
            await asyncio.to_thread(embed_batch_own_server, ["a", "b", "c"], principal=operator.principal)
        assert len(server.requests) == before

        # Another vector size than the Test measured: nothing adopted.
        server.dimension = DIMENSION + 1
        with pytest.raises(EmbeddingResponseError, match="own_server_embedding_dimension_mismatch"):
            await asyncio.to_thread(embed_batch_own_server, ["gamma"], principal=operator.principal)
        server.dimension = DIMENSION

        # Server down: a failed request at zero cost, no NEAR fallback.
        server.mode = "down"
        with pytest.raises(EmbeddingResponseError, match="own_server_unreachable"):
            await asyncio.to_thread(embed_batch_own_server, ["delta"], principal=operator.principal)
        server.mode = "ok"
        snapshot, rows = await _rows("memory_embedding")
        assert all(row["actual_cost_microusd"] == 0 for row in rows if row["state"] == "settled")
        assert snapshot["unpriced_requests"] == 0 and isolated_broker._active_operation_id is None
    finally:
        reset_runtime_context(tokens)

    # Runtime status names every own-server slot with its plain state (local only).
    before = len(server.requests)
    runtime = (await client.get("/api/runtime/status")).json()["model_fabric"]["own_server"]
    assert runtime["slots"]["embedding"]["status"] == "ready" and runtime["slots"]["text"]["status"] == "ready"
    assert len(server.requests) == before
    assert {request.url.host for request in server.requests} == {ADDRESS}


async def _seed_memories(count):
    from src.db.engine import get_session
    from src.db.models import Memory
    ids = []
    async with get_session() as db:
        for index in range(count):
            memory = Memory(content=f"Synthetic fixture memory number {index} about the garden project.")
            db.add(memory)
            ids.append(memory.id)
        await db.commit()
    return sorted(ids)


async def _start(client, revision, destination, *, acknowledged=True, max_items=100):
    body = {"expected_policy_revision": revision, "max_items": max_items,
        "memory_egress_acknowledged": acknowledged, "request_uuid": str(uuid4())}
    if destination is not None:
        body["memory_egress_destination"] = destination
    return await client.post("/api/settings/model-fabric/near-tee/embedding-reindex", json=body)


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_reindex_names_the_destination_and_new_endpoint_is_a_new_namespace(client, model_fabric_workspace,
        keyless_openrouter, monkeypatch, isolated_broker):
    from src.approval.runtime import reset_runtime_context
    from src.memory.near_embedding_reindex import wait_for_reindex
    from src.memory.vector_store import search_with_status
    from src.workflows.job_runtime import durable_job_repository

    server = SlotServer()
    monkeypatch.setattr("tests.test_own_server_text_slot.OwnServer", lambda: server)
    server, operator, payload = await _ready(client, monkeypatch)
    payload = await _add_slots(client, payload)
    revision = payload["egress_revision"]
    assert (await _test(client, "embedding", "embedding"))["outcome"] == "passed"
    ids = await _seed_memories(3)

    status = (await client.get("/api/settings/model-fabric/near-tee/embedding-reindex")).json()
    assert status["provider"] == "own_server" and status["recall_mode"] == "lexical"
    assert "your own server" in status["notice"]
    destination = status["destination"]
    assert destination["host"] == HOST and destination["endpoint_revision"] == 1
    assert (await client.get("/api/settings/model-fabric")).json()["own_server"]["embedding_index"]["destination"] == (
        destination)

    # Recall stays lexical, with no contact, until the re-index completes.
    tokens = _bind(operator)
    try:
        before = len(server.requests)
        assert (await asyncio.to_thread(search_with_status, "garden"))[1] is True
        assert len(server.requests) == before
    finally:
        reset_runtime_context(tokens)

    before = len(server.posts("/v1/embeddings"))
    unacknowledged = await _start(client, revision, destination["id"], acknowledged=False)
    assert unacknowledged.status_code == 403
    unnamed = await _start(client, revision, None)
    assert unnamed.status_code == 403 and unnamed.json()["detail"] == "own_server_memory_egress_destination_required"
    elsewhere = await _start(client, revision, "own_server:other.example:18081:r1")
    assert elsewhere.status_code == 409 and elsewhere.json()["detail"] == "own_server_memory_egress_destination_changed"
    assert len(server.posts("/v1/embeddings")) == before

    # Operator-started run: batches of two, checkpointed, zero cost.
    started = await _start(client, revision, destination["id"], max_items=2)
    assert started.status_code == 200, started.text
    job_id = started.json()["job"]["job_id"]
    await wait_for_reindex(job_id)
    partial = (await client.get("/api/settings/model-fabric/near-tee/embedding-reindex")).json()
    assert partial["job"]["status"] == "succeeded" and partial["job"]["indexed_items"] == 2
    assert partial["index_complete"] is False and partial["recall_mode"] == "lexical"
    durable = await durable_job_repository.get_job(job_id)
    assert "own_server_embedding_egress" in durable["declared_authority"]["permissions"]
    assert durable["declared_authority"]["memory_egress_destination"]["id"] == destination["id"]

    # Resume: the next run skips the indexed memories and completes.
    resumed = await _start(client, revision, destination["id"])
    await wait_for_reindex(resumed.json()["job"]["job_id"])
    done = (await client.get("/api/settings/model-fabric/near-tee/embedding-reindex")).json()
    assert done["job"]["skipped_existing"] == 2 and done["job"]["indexed_items"] == 1
    assert done["index_complete"] is True and done["recall_mode"] == "semantic" and done["notice"] is None
    batches = [len(json.loads(request.content)["input"]) for request in server.posts("/v1/embeddings")[before:]]
    assert batches == [2, 1]

    tokens = _bind(operator)
    try:
        before = len(server.posts("/v1/embeddings"))
        results, degraded = await asyncio.to_thread(search_with_status, "garden project")
        assert degraded is False and {row["id"] for row in results} <= set(ids) and results
        assert len(server.posts("/v1/embeddings")) == before + 1  # the query, on the own server

        # A re-check that finds new addresses is a new endpoint revision: the
        # consent and Test no longer bind, the old namespace is never queried
        # and recall is lexical again, without contact.
        server.addresses = ["100.101.102.104"]
        server.allowed.add("100.101.102.104")
        checked = await client.post("/api/settings/model-fabric/own-server/check",
            json={"expected_policy_revision": revision, "base_url": BASE_URL})
        assert checked.status_code == 200, checked.text
        assert checked.json()["own_server_check"]["endpoint_revision"] == 2
        before = len(server.requests)
        assert (await asyncio.to_thread(search_with_status, "garden"))[1] is True
        assert len(server.requests) == before
    finally:
        reset_runtime_context(tokens)
    snapshot, rows = await _rows("memory_embedding")
    assert rows and all(row["actual_cost_microusd"] == 0 for row in rows) and snapshot["unpriced_requests"] == 0


async def _upload(shots, monkeypatch, *, capture_id, color):
    from src.observer.local_capture_upload import ingest_local_capture
    monkeypatch.setenv("SERAPH_SCREENSHOT_FOLDER", str(shots))
    result = await ingest_local_capture(content=_png((64, 48), color), app_name="Code", window_title="own_server.py",
        captured_at=datetime.now(timezone.utc) - timedelta(minutes=1), capture_id=capture_id,
        local_analysis={"provider": "apple-vision", "text": "def own_server_transport("},
        uploader={"device_id": "mac-local-1", "pairing_id": "pair-local-1"})
    assert result.status == "accepted", result
    return result.observation_id


async def _details(observation_id):
    from src.db.engine import get_session
    from src.db.models import ScreenObservation
    from src.observer.screenshot_semantic_analysis import (
        semantic_analysis_from_details, semantic_analysis_status_from_details,
    )
    async with get_session() as db:
        observation = await db.get(ScreenObservation, observation_id)
    details = json.loads(observation.details_json or "[]")
    return semantic_analysis_from_details(details), semantic_analysis_status_from_details(details) or {}


async def _analyze(operator):
    from src.approval.runtime import reset_runtime_context
    from src.observer.screenshot_folder_source import analyze_pending_screenshot_folder_observations
    tokens = _bind(operator)
    try:
        return await analyze_pending_screenshot_folder_observations(limit=5, concurrency=1)
    finally:
        reset_runtime_context(tokens)


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_screenshots_on_own_server_use_json_schema_only_after_a_passing_check(client, model_fabric_workspace,
        keyless_openrouter, monkeypatch, tmp_path, isolated_broker):
    server = SlotServer()
    monkeypatch.setattr("tests.test_own_server_text_slot.OwnServer", lambda: server)
    server, operator, payload = await _ready(client, monkeypatch)
    payload = await _add_slots(client, payload, embedding=False, vision=True)
    vision = payload["own_server"]["slots"]["vision"]
    assert vision["status"] == "ready" and vision["structured_output"]["mode"] == "prompt_json"
    chosen = await client.put("/api/settings/screen-analysis", json={"provider": "own_server"})
    assert chosen.status_code == 200 and chosen.json()["provider"] == "own_server", chosen.text
    shots = tmp_path / "shots"

    # No structured-output check yet: strictly validated prompt JSON.
    first = await _upload(shots, monkeypatch, capture_id="cap-own-0001", color=(10, 200, 30))
    assert (await _analyze(operator)).analyzed == 1
    request = server.posts("/v1/chat/completions")[-1]
    body = json.loads(request.content)
    assert request.url.host == ADDRESS and "response_format" not in body and body["model"] == MODEL
    assert body["messages"][0]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
    analysis, status = await _details(first)
    assert analysis["summary"] == "Editing on your own server." and status["profile_id"] == "own_server.vision"
    assert status["own_server_label"] == f"Your own server — screenshots are sent unencrypted to {HOST}"

    # A passing check of this exact profile switches requests to json_schema.
    assert (await _test(client, "vision", "vision"))["outcome"] == "passed"
    checked = await _test(client, "vision", "structured_output")
    assert checked["outcome"] == "passed" and checked["own_server_test"]["structured_mode"] == "json_schema"
    second = await _upload(shots, monkeypatch, capture_id="cap-own-0002", color=(200, 10, 30))
    assert (await _analyze(operator)).analyzed == 1
    body = json.loads(server.posts("/v1/chat/completions")[-1].content)
    assert body["response_format"]["json_schema"]["name"] == ANALYSIS_SCHEMA_NAME
    assert (await _details(second))[0]["summary"] == "Editing on your own server."

    # A later failing check replaces it: back to prompt JSON; a non-JSON
    # answer fails the analysis visibly.
    server.structured_ok = False
    assert (await _test(client, "vision", "structured_output"))["own_server_test"]["structured_mode"] == "prompt_json"
    server.vision_answer = "The user is coding."
    third = await _upload(shots, monkeypatch, capture_id="cap-own-0003", color=(90, 10, 230))
    assert (await _analyze(operator)).failed == 1
    assert "response_format" not in json.loads(server.posts("/v1/chat/completions")[-1].content)
    assert (await _details(third))[1]["reason"] == "own_server_vision_output_invalid:prompt_json"

    # Server down: the analysis fails; nothing goes to NEAR.
    server.mode = "down"
    fourth = await _upload(shots, monkeypatch, capture_id="cap-own-0004", color=(5, 5, 5))
    assert (await _analyze(operator)).failed == 1
    assert (await _details(fourth))[1]["reason"] == "own_server_unreachable"
    snapshot, rows = await _rows("screenshot_image_analysis")
    assert rows and all(row["actual_cost_microusd"] == 0 for row in rows if row["state"] == "settled")
    assert snapshot["unpriced_requests"] == 0 and isolated_broker._active_operation_id is None
    assert {request.url.host for request in server.requests} == {ADDRESS}


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_a_failed_test_never_undoes_the_last_pass(client, model_fabric_workspace, keyless_openrouter,
        monkeypatch, isolated_broker):
    """ADR-040: a Test is needed again only when the endpoint revision, model or
    profile changes. A later Test that cannot reach the server keeps the last
    passing embedding Test (memory search stays on, same namespace) and the
    vision structured-output mode; only a parsed answer that does not follow
    the schema switches screenshots back to prompt JSON."""
    from src.approval.runtime import reset_runtime_context
    from src.memory.embedder import embedding_metadata

    server = SlotServer()
    monkeypatch.setattr("tests.test_own_server_text_slot.OwnServer", lambda: server)
    server, operator, payload = await _ready(client, monkeypatch)
    await _add_slots(client, payload, embedding=True, vision=True)
    assert (await _test(client, "embedding", "embedding"))["outcome"] == "passed"
    assert (await _test(client, "vision", "structured_output"))["outcome"] == "passed"
    tokens = _bind(operator)
    try:
        before = await asyncio.to_thread(embedding_metadata)
    finally:
        reset_runtime_context(tokens)
    assert before is not None

    # (a) Server down: the embedding Test fails, the slot stays ready.
    server.mode = "down"
    failed = await _test(client, "embedding", "embedding")
    assert failed["outcome"] != "passed" and failed["own_server_test"]["dimension"] is None
    # (b) Server down: the structured-output check fails by contact, not by schema.
    contact = await _test(client, "vision", "structured_output")
    assert contact["outcome"] != "passed" and contact["own_server_test"]["structured_mode"] == "json_schema"
    server.mode = "ok"
    slots = (await client.get("/api/settings/model-fabric")).json()["own_server"]["slots"]
    assert slots["embedding"]["status"] == "ready" and slots["embedding"]["test"]["dimension"] == DIMENSION
    assert slots["embedding"]["test_required"] is False
    assert slots["vision"]["structured_output"]["mode"] == "json_schema"
    tokens = _bind(operator)
    try:
        assert await asyncio.to_thread(embedding_metadata) == before
    finally:
        reset_runtime_context(tokens)

    # A parsed answer that does not follow the schema is a failing check.
    server.structured_ok = False
    mismatch = await _test(client, "vision", "structured_output")
    assert mismatch["outcome"] != "passed" and mismatch["own_server_test"]["structured_mode"] == "prompt_json"
    slots = (await client.get("/api/settings/model-fabric")).json()["own_server"]["slots"]
    assert slots["vision"]["structured_output"]["mode"] == "prompt_json"
    assert slots["embedding"]["status"] == "ready"


_NEAR_WORDING = __import__("re").compile(r"NEAR|near[ _]tee")


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_own_server_reindex_never_names_near(client, model_fabric_workspace, keyless_openrouter, monkeypatch,
        isolated_broker):
    """Start, progress, cancel and failure of an own-server re-index: every
    reason, notice and label the operator reads names the own server."""
    from src.memory.near_embedding_reindex import wait_for_reindex

    server = SlotServer()
    monkeypatch.setattr("tests.test_own_server_text_slot.OwnServer", lambda: server)
    server, _operator, payload = await _ready(client, monkeypatch)
    payload = await _add_slots(client, payload)
    revision = payload["egress_revision"]
    texts = []

    def seen(response):
        body = response.json()
        if isinstance(body, dict):
            body = {key: value for key, value in body.items() if key != "schema_version"}
        texts.append(json.dumps(body))
        return response

    # Before the Test: the refusal and the status name the own server.
    seen(await client.get("/api/settings/model-fabric/near-tee/embedding-reindex"))
    seen(await _start(client, revision, None))
    assert (await _test(client, "embedding", "embedding"))["outcome"] == "passed"
    await _seed_memories(3)
    status = seen(await client.get("/api/settings/model-fabric/near-tee/embedding-reindex")).json()
    destination = status["destination"]["id"]
    seen(await _start(client, revision, destination, acknowledged=False))
    seen(await _start(client, revision, "own_server:elsewhere:1:r1"))

    # Progress: a partial run, then its status.
    started = seen(await _start(client, revision, destination, max_items=2))
    await wait_for_reindex(started.json()["job"]["job_id"])
    progress = seen(await client.get("/api/settings/model-fabric/near-tee/embedding-reindex")).json()
    assert progress["index_reason_code"] == "own_server_reindex_items_remaining"

    # Cancel: an unknown job, then a finished one.
    unknown = seen(await client.post("/api/settings/model-fabric/near-tee/embedding-reindex/cancel",
        json={"job_id": "near-reindex:" + "0" * 40}))
    assert unknown.status_code == 404 and unknown.json()["detail"] == "own_server_reindex_job_not_found"
    seen(await client.post("/api/settings/model-fabric/near-tee/embedding-reindex/cancel",
        json={"job_id": started.json()["job"]["job_id"]}))

    # Failure: the server is down during the run.
    server.mode = "down"
    failing = seen(await _start(client, revision, destination))
    await wait_for_reindex(failing.json()["job"]["job_id"])
    failed = seen(await client.get("/api/settings/model-fabric/near-tee/embedding-reindex")).json()
    assert failed["job"]["status"] == "blocked" and failed["job"]["reason_code"] == "own_server_unreachable"
    server.mode = "ok"
    seen(await client.get("/api/settings/model-fabric"))

    # The projection itself fails: still the own server's notice and code.
    from src.memory import near_embedding_reindex as reindex

    def unreadable():
        raise RuntimeError("fixture: metadata unreadable")
    with monkeypatch.context() as patch:
        patch.setattr(reindex, "_slot_and_metadata", unreadable)
        broken = seen(await client.get("/api/settings/model-fabric/near-tee/embedding-reindex")).json()
    assert broken["provider"] == "own_server" and broken["slot_reason_code"] == "own_server_embedding_metadata_unavailable"
    assert broken["notice"] == reindex.OWN_SERVER_LEXICAL_NOTICE

    for text in texts:
        body = json.loads(text)
        if isinstance(body, dict) and "near_tee" in body and "own_server" in body:
            # The full settings payload carries NEAR's own section and the
            # other slots' providers; the re-index part is what this operator
            # reads for the re-index.
            text = json.dumps(body["own_server"]["embedding_index"])
        assert not _NEAR_WORDING.search(text), text

    from src.model_fabric.retirement import own_server_reason_label
    for code in ("own_server_reindex_items_remaining", "own_server_reindex_job_not_found",
            "own_server_reindex_failed", "own_server_reindex_interrupted", "own_server_index_stale",
            "own_server_index_changed_during_run", "own_server_reindex_already_running",
            "own_server_memory_egress_acknowledgement_required", "own_server_memory_egress_destination_required",
            "own_server_memory_egress_destination_changed"):
        label = own_server_reason_label(code, base_url=BASE_URL)
        assert label and not _NEAR_WORDING.search(label), (code, label)


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_own_server_reasoning_effort_forwarding_and_validation(client, model_fabric_workspace,
        keyless_openrouter, monkeypatch, tmp_path, isolated_broker):
    server = SlotServer()
    monkeypatch.setattr("tests.test_own_server_text_slot.OwnServer", lambda: server)
    server, operator, payload = await _ready(client, monkeypatch)

    # Embedding rejects reasoning_effort (422); invalid value rejects (422).
    bad_embed = await client.put(
        "/api/settings/model-fabric",
        json={
            "expected_policy_revision": payload["egress_revision"],
            "own_server": {
                "base_url": BASE_URL,
                "slot_providers": {"embedding": "own_server"},
                "slots": {"embedding": slot_payload(max_output_tokens=1, reasoning_effort="none")},
            },
        },
    )
    assert bad_embed.status_code == 422
    assert bad_embed.json()["detail"] == "own_server_embedding_reasoning_unsupported"

    bad_value = await client.put(
        "/api/settings/model-fabric",
        json={
            "expected_policy_revision": payload["egress_revision"],
            "own_server": {
                "base_url": BASE_URL,
                "slot_providers": {"text": "own_server"},
                "slots": {"text": slot_payload(reasoning_effort="ultra")},
            },
        },
    )
    assert bad_value.status_code == 422

    # Vision defaults reasoning_effort="none" when unset; text forwards explicit "high" cleanly.
    saved = await client.put(
        "/api/settings/model-fabric",
        json={
            "expected_policy_revision": payload["egress_revision"],
            "own_server": {
                "base_url": BASE_URL,
                "slot_providers": {"text": "own_server", "vision": "own_server"},
                "slots": {
                    "text": slot_payload(max_input_tokens=524288, max_output_tokens=65536, reasoning_effort="high"),
                    "vision": slot_payload(max_input_tokens=524288, max_output_tokens=65536),
                },
            },
        },
    )
    assert saved.status_code == 200, saved.text
    saved_json = saved.json()
    assert saved_json["own_server"]["slots"]["text"]["reasoning_effort"] == "high"
    assert saved_json["own_server"]["slots"]["vision"]["reasoning_effort"] is None

    assert (await client.put("/api/settings/screen-analysis", json={"provider": "own_server"})).status_code == 200
    shots = tmp_path / "shots"
    await _upload(shots, monkeypatch, capture_id="cap-own-reason-1", color=(15, 25, 35))
    assert (await _analyze(operator)).analyzed == 1
    vision_body = json.loads(server.posts("/v1/chat/completions")[-1].content)
    assert vision_body["reasoning_effort"] == "none"

    from src.approval.runtime import reset_runtime_context
    from tests.test_own_server_text_slot import _report

    tokens = _bind(operator)
    try:
        before = len(server.posts("/v1/chat/completions"))
        text_resp = await _report(operator)()
        assert text_resp is not None
        chat_body = json.loads(server.posts("/v1/chat/completions")[before].content)
        assert chat_body["reasoning_effort"] == "high"
    finally:
        reset_runtime_context(tokens)

    # Own-server test probe uses max_tokens=64 and reasoning_effort="none".
    test_res = await _test(client, "text", "text")
    assert test_res["outcome"] == "passed"
    probe_body = json.loads(server.posts("/v1/chat/completions")[-1].content)
    assert probe_body["max_tokens"] == 64
    assert probe_body["reasoning_effort"] == "none"


def test_parse_models_with_metadata_sanitizes_hangar_fields():
    from src.model_fabric.own_server_endpoint import parse_models_with_metadata

    raw = json.dumps({
        "object": "list",
        "data": [
            {
                "id": "qwen4-35b-a3b",
                "status": "up",
                "context_length": 524288,
                "max_completion_tokens": 32768,
                "capabilities": ["tools", "vision", "reasoning", "ignored_cap"],
                "default_parameters": {
                    "temperature": 1.0,
                    "top_p": 0.95,
                    "top_k": 20,
                    "presence_penalty": 0.0,
                    "bogus": 999,
                },
                "mode_parameters": {
                    "non_thinking": {
                        "temperature": 0.7,
                        "top_p": 0.8,
                        "presence_penalty": 1.5,
                        "min_p": -1.0,  # out of range -> dropped
                    }
                },
            },
            {"id": "bad\x01id"},
        ],
    }).encode("utf-8")
    models, dropped, metadata = parse_models_with_metadata(raw)
    assert models == ("qwen4-35b-a3b",)
    assert dropped == 1
    assert metadata == {
        "qwen4-35b-a3b": {
            "context_length": 524288,
            "max_completion_tokens": 32768,
            "capabilities": ["tools", "vision", "reasoning"],
            "status": "up",
            "default_parameters": {"temperature": 1.0, "top_p": 0.95, "top_k": 20, "presence_penalty": 0.0},
            "mode_parameters": {
                "non_thinking": {"temperature": 0.7, "top_p": 0.8, "presence_penalty": 1.5}
            },
        }
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_hangar_models_metadata_persisted_and_applied(
    client, model_fabric_workspace, keyless_openrouter, monkeypatch, tmp_path, isolated_broker,
):
    from src.approval.runtime import reset_runtime_context
    from tests.test_own_server_text_slot import _report

    server = SlotServer()
    server.models = [
        {
            "id": MODEL,
            "status": "up",
            "context_length": 524288,
            "max_completion_tokens": 32768,
            "capabilities": ["tools", "vision", "reasoning"],
            "default_parameters": {"temperature": 1.0, "top_p": 0.95, "presence_penalty": 0.0},
            "mode_parameters": {
                "non_thinking": {"temperature": 0.7, "top_p": 0.8, "presence_penalty": 1.5},
            },
        }
    ]
    monkeypatch.setattr("tests.test_own_server_text_slot.OwnServer", lambda: server)
    server, operator, payload = await _ready(client, monkeypatch)

    # /check returns and persists Hangar metadata.
    checked = await client.post(
        "/api/settings/model-fabric/own-server/check",
        json={"expected_policy_revision": payload["egress_revision"], "base_url": BASE_URL},
    )
    assert checked.status_code == 200, checked.text
    check_meta = checked.json()["own_server_check"]["model_metadata"][MODEL]
    assert check_meta["context_length"] == 524288
    assert check_meta["max_completion_tokens"] == 32768
    settings_json = (await client.get("/api/settings/model-fabric")).json()
    assert settings_json["own_server"]["endpoint"]["model_metadata"][MODEL] == check_meta

    # Text slot with reasoning_effort="high" and temperature=None applies default_parameters.
    saved = await client.put(
        "/api/settings/model-fabric",
        json={
            "expected_policy_revision": settings_json["egress_revision"],
            "own_server": {
                "base_url": BASE_URL,
                "slot_providers": {"text": "own_server", "vision": "own_server"},
                "slots": {
                    "text": slot_payload(max_input_tokens=524288, max_output_tokens=32768, reasoning_effort="high"),
                    "vision": slot_payload(max_input_tokens=524288, max_output_tokens=32768),
                },
            },
        },
    )
    assert saved.status_code == 200, saved.text

    tokens = _bind(operator)
    try:
        before = len(server.posts("/v1/chat/completions"))
        await _report(operator)()
        text_body = json.loads(server.posts("/v1/chat/completions")[before].content)
        assert text_body["temperature"] == 1.0
        assert text_body["top_p"] == 0.95
        assert text_body["presence_penalty"] == 0.0
    finally:
        reset_runtime_context(tokens)

    # Vision slot with reasoning_effort="none" and temperature=None uses mode_parameters.non_thinking.
    assert (await client.put("/api/settings/screen-analysis", json={"provider": "own_server"})).status_code == 200
    shots = tmp_path / "shots"
    await _upload(shots, monkeypatch, capture_id="cap-hangar-meta-1", color=(20, 40, 60))
    assert (await _analyze(operator)).analyzed == 1
    vision_body = json.loads(server.posts("/v1/chat/completions")[-1].content)
    assert vision_body["reasoning_effort"] == "none"
    assert vision_body["temperature"] == 0.7
    assert vision_body["top_p"] == 0.8
    assert vision_body["presence_penalty"] == 1.5

    # Explicit user temperature overrides default_parameters.temperature.
    settings_after = (await client.get("/api/settings/model-fabric")).json()
    resaved = await client.put(
        "/api/settings/model-fabric",
        json={
            "expected_policy_revision": settings_after["egress_revision"],
            "own_server": {
                "base_url": BASE_URL,
                "slot_providers": {"text": "own_server"},
                "slots": {
                    "text": slot_payload(
                        max_input_tokens=524288,
                        max_output_tokens=32768,
                        temperature=0.2,
                        reasoning_effort="high",
                    ),
                },
            },
        },
    )
    assert resaved.status_code == 200, resaved.text
    tokens = _bind(operator)
    try:
        before = len(server.posts("/v1/chat/completions"))
        await _report(operator)()
        override_body = json.loads(server.posts("/v1/chat/completions")[before].content)
        assert override_body["temperature"] == 0.2
        assert override_body["top_p"] == 0.95
    finally:
        reset_runtime_context(tokens)


def test_endpoint_from_payload_rejects_unsanitized_model_metadata():
    from src.model_fabric.configuration import OWN_SERVER_ENDPOINT_SCHEMA_VERSION, _endpoint_from_payload

    valid = {
        "schema_version": OWN_SERVER_ENDPOINT_SCHEMA_VERSION,
        "base_url": BASE_URL,
        "scheme": "http",
        "host": HOST,
        "port": 18081,
        "path": "/v1",
        "addresses": [ADDRESS],
        "checked_at": "2026-12-17T09:00:00+00:00",
        "revision": 1,
        "last_revision": 1,
        "models": [MODEL],
        "models_dropped": 0,
        "address_changed": False,
        "model_metadata": {MODEL: {"context_length": 524288, "default_parameters": {"temperature": 1.0}}},
    }
    assert _endpoint_from_payload(valid) is not None

    bad_range = {
        **valid,
        "model_metadata": {MODEL: {"default_parameters": {"top_p": 999}}},
    }
    assert _endpoint_from_payload(bad_range) is None

    bad_extra = {
        **valid,
        "model_metadata": {MODEL: {"context_length": 524288, "unexpected": "x"}},
    }
    assert _endpoint_from_payload(bad_extra) is None
