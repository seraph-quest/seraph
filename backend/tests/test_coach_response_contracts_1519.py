"""#1519 Coach contracts: every route declares its response model and its request body.

The structural test pins each /api/coach/* route's declared ``response_model`` to the
endpoint's own return annotation — exactly the model FastAPI infers as the baseline —
so the declaration cannot narrow serialization. The payload test drives the journal,
evidence and status routes through the test client on a fixed fake clock and asserts
every body equals ``jsonable_encoder`` of the domain object the journal returns: the
baseline (unfiltered) serialization, so any field a response model omits fails here.
Conversation turns and proposal confirmation need the Cordis research host; their
bodies are asserted with intercepted transport by test_coach_conversation_route_1474.

The request-body test fails any /api/coach/* route that takes a body without
declaring it in the OpenAPI export (the source of the generated frontend client),
and any handler that reads its raw request body around the declaration. The wire
behaviour of the declared bodies is pinned by test_coach_request_contracts_1519.
"""

import ast
import inspect
import textwrap
import typing
from datetime import UTC, date, datetime
from pathlib import Path

from fastapi import APIRouter, FastAPI, Request

from fastapi.dependencies.utils import get_typed_return_annotation
from fastapi.encoders import jsonable_encoder
from httpx import ASGITransport, AsyncClient

from config.settings import settings
from src.coach.checkins import CheckinKind
from tests.support.application import serving_app
from tests.support.clock import use_fake_clock
from tests.test_coach_journal import coach_owners  # noqa: F401 - shared fixture

# The route-count cross-check the ticket asks for: the app surface must equal the
# decorator count in src/api/coach.py and this pinned total.
COACH_ROUTE_COUNT = 36
_FIXED_START = datetime(2026, 12, 12, 9, 0, tzinfo=UTC).timestamp()


# The only /api/coach write routes that take no request body. Every other
# non-GET route must declare one; a stale entry here fails too.
BODYLESS_WRITES = {
    ("POST", "/api/coach/journal/records/{item_key}/discard"),
    ("POST", "/api/coach/journal/{collection}/{item_key}/trash"),
    ("POST", "/api/coach/journal/checkins/{kind}/answer"),
}
_RAW_BODY_READS = {"stream", "body", "json", "form"}


def _coach_routes(app):
    return [route for route in app.routes if getattr(route, "path", "").startswith("/api/coach")]


def _raw_body_reads(endpoint) -> list[str]:
    """Calls in a handler that read the request body around its declaration."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(endpoint)))
    reads = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        function = node.func
        if (isinstance(function, ast.Attribute) and function.attr in _RAW_BODY_READS
                and isinstance(function.value, ast.Name) and function.value.id == "request"):
            reads.append(f"request.{function.attr}()")
        elif isinstance(function, ast.Name) and function.id == "_private_json":
            reads.append("_private_json()")
    return reads


def undeclared_request_bodies(app, *, prefix="/api/coach", bodyless_writes=frozenset()) -> list[str]:
    """Every way a route under ``prefix`` can take a body its OpenAPI operation does not declare."""
    schema = app.openapi()
    problems = []
    seen_bodyless = set()
    for route in app.routes:
        if not getattr(route, "path", "").startswith(prefix):
            continue
        for read in _raw_body_reads(route.endpoint):
            problems.append(f"{route.path} reads its raw body with {read} instead of a declared body")
        for method in sorted(route.methods):
            operation = schema["paths"][route.path][method.lower()]
            bodyless = method == "GET" or (method, route.path) in bodyless_writes
            seen_bodyless.update({(method, route.path)} & set(bodyless_writes))
            if bodyless and "requestBody" in operation:
                problems.append(f"{method} {route.path} is listed as bodyless but declares a body")
            if not bodyless and operation.get("requestBody", {}).get("required") is not True:
                problems.append(f"{method} {route.path} takes a body it does not declare")
    problems.extend(f"stale bodyless entry {method} {path}" for method, path in sorted(set(bodyless_writes) - seen_bodyless))
    return problems


def test_every_coach_route_declares_its_response_contract():
    app = serving_app()
    routes = _coach_routes(app)
    source = Path(__file__).resolve().parents[1] / "src" / "api" / "coach.py"
    tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
    decorated = sum(
        1
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef)
        for decorator in node.decorator_list
        if isinstance(decorator, ast.Call)
        and isinstance(decorator.func, ast.Attribute)
        and isinstance(decorator.func.value, ast.Name)
        and decorator.func.value.id == "router"
    )
    assert len(routes) == decorated == COACH_ROUTE_COUNT
    for route in routes:
        # The declared model is exactly what FastAPI infers from the return
        # annotation, so the baseline serialization cannot change.
        assert route.response_model is not None, route.path
        assert route.response_model == get_typed_return_annotation(route.endpoint), route.path


def test_every_coach_route_with_a_body_declares_it():
    from src.api.coach import DeclaredBody, declared_body_model

    app = serving_app()
    assert undeclared_request_bodies(app, bodyless_writes=BODYLESS_WRITES) == []

    schema = app.openapi()
    declared = {}
    for route in _coach_routes(app):
        model = declared_body_model(route)
        if model is None:
            continue
        # The handler's DeclaredBody[...] type is the model the route documents.
        hints = typing.get_type_hints(route.endpoint, include_extras=True)
        handles = [typing.get_args(hint)[0] for hint in hints.values() if typing.get_origin(hint) is typing.Annotated
                   and typing.get_origin(typing.get_args(hint)[0]) is DeclaredBody]
        assert [typing.get_args(handle)[0] for handle in handles] == [model], route.path
        (method,) = route.methods
        content = schema["paths"][route.path][method.lower()]["requestBody"]["content"]
        declared[(method, route.path)] = content
    # The eleven private JSON bodies are the routes that used to parse their
    # raw request; each now names its model in the contract.
    expected_json = {
        ("PUT", "/api/coach/evidence/settings/{source}"): "EvidenceSourceBody",
        ("POST", "/api/coach/journal/search"): "SearchJournalBody",
        ("POST", "/api/coach/journal/records"): "RecordInput",
        ("PUT", "/api/coach/journal/records/{record_id}"): "RecordUpdate",
        ("POST", "/api/coach/journal/records/{record_id}/practice"): "PracticeInput",
        ("POST", "/api/coach/journal/records/{record_id}/outcome"): "PrincipleOutcomeInput",
        ("POST", "/api/coach/journal/activity"): "ManualExerciseInput",
        ("PUT", "/api/coach/journal/checkins/preferences"): "CheckinPreferences",
        ("PUT", "/api/coach/journal/rhythm"): "RhythmSettings",
        ("POST", "/api/coach/conversation/proposals/{proposal_id}/confirm"): "CoachConfirmation",
        ("POST", "/api/coach/conversation/turns"): "CoachTurnInput",
    }
    assert set(declared) == set(expected_json)
    for key, model_name in expected_json.items():
        assert list(declared[key]) == ["application/json"], key
        reference = declared[key]["application/json"]["schema"]["$ref"].rsplit("/", 1)[1]
        assert reference.removesuffix("-Input") == model_name, key
        assert reference in schema["components"]["schemas"], key

    # The thread revision the composer reads from a header is in the contract too.
    thread_read = schema["paths"]["/api/coach/journal/threads/{thread_id}"]["get"]["responses"]["200"]
    assert thread_read["headers"]["X-Coach-Thread-Revision"]["schema"] == {"type": "integer"}


def test_undeclared_body_check_fails_a_route_that_reads_its_raw_body():
    router = APIRouter(prefix="/api/coach")

    @router.post("/raw")
    async def raw(request: Request) -> dict:
        return await request.json()

    @router.post("/listed")
    async def listed(body: dict[str, int]) -> dict[str, int]:
        return body

    app = FastAPI()
    app.include_router(router)
    assert undeclared_request_bodies(app, bodyless_writes={("POST", "/api/coach/listed"), ("POST", "/api/coach/gone")}) == [
        "/api/coach/raw reads its raw body with request.json() instead of a declared body",
        "POST /api/coach/raw takes a body it does not declare",
        "POST /api/coach/listed is listed as bodyless but declares a body",
        "stale bodyless entry POST /api/coach/gone",
    ]


async def test_coach_payloads_keep_every_contract_field(coach_owners, monkeypatch):
    from src.api.coach import CoachThreadRead
    from src.coach.conversation import conversation_status
    from src.coach.journal_contracts import RecordInput
    from src.coach.journal_models import KeelThread
    from src.db.coach_models import CoachJournalItem
    from src.db.engine import get_session
    from src.runtime_plugins.coach_seam import coach_seam

    operator, _ = coach_owners
    journal = coach_seam.journal()
    # Seed records and one trashed thread directly through the journal / DB.
    pn_1 = (await journal.create_record(operator, RecordInput(type="pain", title="Missed the train", status="reflected"))).record.id
    dc_1 = (await journal.create_record(operator, RecordInput(type="decision", title="decision note", status="reviewed"))).record.id
    si_1 = (await journal.create_record(operator, RecordInput(type="self_image", title="Calm self", status="living"))).record.id
    wn_1 = (await journal.create_record(operator, RecordInput(type="win", title="Shipped", status="logged"))).record.id
    pr_1 = (await journal.create_record(operator, RecordInput(type="principle", title="Protect time", status="active"))).record.id
    await journal.keep_draft(operator, pr_1, expected_revision=1)
    assert dc_1
    async with get_session() as session:
        session.add(CoachJournalItem(
            owner_identity_id=operator.operator_identity_id,
            collection="threads",
            item_key="th_1",
            document_json=KeelThread(
                id="th_1", title="My thread", messages="[]", created_at=20, updated_at=25,
                mode="reflect", about_record=pn_1, deleted_at=42,
            ).model_dump_json(),
            deleted_at=42,
        ))

    monkeypatch.setattr(settings, "operator_auth_secret", "fixture-only")
    with use_fake_clock(start=_FIXED_START):
        async with AsyncClient(
            transport=ASGITransport(app=serving_app()), base_url="http://test",
            headers={"origin": "http://localhost:3001"},
            cookies={settings.operator_auth_cookie_name: "coach-test-token-0"},
        ) as client:
            async def body_of(method, path, **kwargs):
                response = await client.request(method, path, **kwargs)
                assert response.status_code == 200, (path, response.text)
                return response.json()

            async def matches(path, method, expected, **kwargs):
                assert await body_of(method, path, **kwargs) == jsonable_encoder(expected), path

            await matches(f"/api/coach/journal/records/{pn_1}", "GET", await journal.read_record(operator, pn_1))

            created = await body_of(
                "POST", "/api/coach/journal/records",
                json={"type": "principle", "title": "If meetings overrun", "status": "active"},
            )
            created_id = created["record"]["id"]
            assert created == jsonable_encoder(await journal.record_view(operator, created_id))
            kept = await body_of("POST", f"/api/coach/journal/records/{created_id}/keep", json={"revision": 1})
            assert kept == jsonable_encoder(await journal.read_record(operator, created_id))

            discardable = await body_of(
                "POST", "/api/coach/journal/records",
                json={"type": "decision", "title": "Protect one hour", "status": "open"},
            )
            discardable_id = discardable["record"]["id"]
            discarded = await body_of("POST", f"/api/coach/journal/records/{discardable_id}/discard")
            moved = await body_of("POST", f"/api/coach/journal/records/{si_1}/trash")

            snapshot = await body_of("GET", "/api/coach/journal/trash")
            expected_snapshot = await journal.list_trash(operator)
            assert snapshot == jsonable_encoder(expected_snapshot)
            by_document = {item.document.id: item for item in expected_snapshot.items}
            assert discarded == jsonable_encoder(by_document[discardable_id])
            assert moved == jsonable_encoder(by_document[si_1])

            thread_item = next(item for item in expected_snapshot.items if item.collection == "threads")
            restored = await body_of(
                "POST", f"/api/coach/journal/trash/threads/{thread_item.document.id}/restore",
                json={"revision": thread_item.revision},
            )
            thread_view = await journal.thread_view(operator, "th_1", include_work_evidence=False)
            assert restored == jsonable_encoder(thread_view.thread)

            deleted = await body_of(
                "POST", f"/api/coach/journal/trash/records/{si_1}/delete", json={"revision": 2, "confirmed": True},
            )
            assert deleted == {"deleted": True}
            remaining = await body_of("GET", "/api/coach/journal/trash")
            assert remaining == jsonable_encoder(await journal.list_trash(operator))
            emptied = await body_of(
                "POST", "/api/coach/journal/trash/empty",
                json={"confirmed": True, "expected_digest": remaining["confirmation_digest"]},
            )
            assert emptied == {"deleted_count": remaining["total"]}

            await matches(
                "/api/coach/journal/search", "POST",
                await journal.search_records(operator, "decision", limit=50), json={"query": "decision"},
            )
            await matches("/api/coach/journal/records", "GET", await journal.list_records(operator))

            version = await body_of("GET", f"/api/coach/journal/records/{wn_1}/version")
            assert version == jsonable_encoder(await journal.record_view(operator, wn_1))
            updated = await body_of(
                "PUT", f"/api/coach/journal/records/{wn_1}",
                json={"type": "win", "title": "Renamed win", "status": "logged",
                      "expected_revision": version["revision"]},
            )
            assert updated == jsonable_encoder(await journal.record_view(operator, wn_1))
            history = await body_of("GET", f"/api/coach/journal/records/{wn_1}/history")
            assert history == jsonable_encoder(await journal.record_history(operator, wn_1))

            practice = await body_of(
                "POST", f"/api/coach/journal/records/{pr_1}/practice",
                json={"kind": "rehearsal", "note": "Rehearsed the rule"},
            )
            outcome = await body_of(
                "POST", f"/api/coach/journal/records/{pr_1}/outcome",
                json={"worked": True, "note": "Held the hour"},
            )
            pr_1_history = await journal.record_history(operator, pr_1)
            assert practice == jsonable_encoder(next(row for row in pr_1_history.practice if row.id == practice["id"]))
            assert outcome == jsonable_encoder(next(row for row in pr_1_history.outcomes if row.id == outcome["id"]))

            activities = await body_of("GET", "/api/coach/journal/activity?start=2026-12-01&end=2026-12-31")
            assert activities == jsonable_encoder(
                await journal.activity_between(operator, date(2026, 12, 1), date(2026, 12, 31)),
            )
            done = await body_of("POST", "/api/coach/journal/activity", json={"exercise": "quiet_room"})
            logged = await journal.activity_between(operator, date(2026, 12, 12), date(2026, 12, 12))
            assert done == jsonable_encoder(next(row for row in logged if row.exercise == "quiet_room"))

            await matches("/api/coach/journal/calibration", "GET", await journal.calibration(operator))
            retention = await body_of("GET", "/api/coach/journal/trash/retention")
            assert retention == {"days": await journal.trash_retention(operator)}
            updated_retention = await body_of("PUT", "/api/coach/journal/trash/retention", json={"days": 14})
            assert updated_retention == {"days": await journal.trash_retention(operator)}

            await matches("/api/coach/journal/checkins/preferences", "GET", await journal.checkin_preferences(operator))
            saved_preferences = await body_of(
                "PUT", "/api/coach/journal/checkins/preferences",
                json={"morning": "08:15", "evening": "20:30"},
            )
            assert saved_preferences == jsonable_encoder(await journal.checkin_preferences(operator))

            answer = await body_of("GET", "/api/coach/journal/checkins/morning/answer")
            assert answer == jsonable_encoder(await journal.checkin_answer(operator, CheckinKind.morning))
            recorded_answer = await body_of("POST", "/api/coach/journal/checkins/morning/answer")
            assert recorded_answer == jsonable_encoder(await journal.checkin_answer(operator, CheckinKind.morning))

            focus = await body_of("GET", "/api/coach/journal/checkins/morning/focus")
            assert focus == jsonable_encoder(await journal.morning_focus(operator))

            await matches("/api/coach/journal/rhythm", "GET", await journal.rhythm(operator))
            saved_rhythm = await body_of(
                "PUT", "/api/coach/journal/rhythm",
                json={"rules": {"morning": {"per": "day"}}, "rest_days": [0, 6]},
            )
            assert saved_rhythm == jsonable_encoder(await journal.rhythm(operator))

            await matches("/api/coach/journal/threads", "GET", await journal.list_threads(operator))
            thread = await body_of("GET", "/api/coach/journal/threads/th_1")
            evidence_view = await journal.thread_view(operator, "th_1", include_work_evidence=True)
            expected_thread = jsonable_encoder(evidence_view.thread)
            expected_thread["work_evidence"] = evidence_view.work_evidence or {}
            assert thread == expected_thread
            # The wire contract is the full thread document plus work evidence.
            assert set(thread) == set(CoachThreadRead.model_fields)

            await matches("/api/coach/evidence/settings", "GET", await journal.work_evidence_settings(operator))
            saved_evidence = await body_of("PUT", "/api/coach/evidence/settings/goals", json={"enabled": True})
            assert saved_evidence == jsonable_encoder(await journal.work_evidence_settings(operator))
            await matches("/api/coach/evidence", "GET", await journal.work_evidence(operator))

            status = await body_of("GET", "/api/coach/conversation/status")
            assert status == jsonable_encoder(await conversation_status())
