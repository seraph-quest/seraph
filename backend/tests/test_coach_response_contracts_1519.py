"""#1519 Coach response contracts: every route declares its model, payloads keep every field.

The structural test pins each /api/coach/* route's declared ``response_model`` to the
endpoint's own return annotation — exactly the model FastAPI infers as the baseline —
so the declaration cannot narrow serialization. The payload test drives the journal,
evidence and status routes through the test client on a fixed fake clock and asserts
every body equals ``jsonable_encoder`` of the domain object the journal returns: the
baseline (unfiltered) serialization, so any field a response model omits fails here.
Conversation turns and proposal confirmation need the Cordis research host; their
bodies are asserted with intercepted transport by test_coach_conversation_route_1474.
"""

import ast
from datetime import UTC, date, datetime
from pathlib import Path

from fastapi.dependencies.utils import get_typed_return_annotation
from fastapi.encoders import jsonable_encoder
from httpx import ASGITransport, AsyncClient

from config.settings import settings
from src.coach.checkins import CheckinKind
from tests.support.application import serving_app
from tests.support.clock import use_fake_clock
from tests.test_coach_keel_import import coach_owners, keel_file, keel_tables  # noqa: F401 - shared fixtures

# The route-count cross-check the ticket asks for: the app surface must equal the
# decorator count in src/api/coach.py and this pinned total.
COACH_ROUTE_COUNT = 37
_FIXED_START = datetime(2026, 12, 12, 9, 0, tzinfo=UTC).timestamp()


def _coach_routes(app):
    return [route for route in app.routes if getattr(route, "path", "").startswith("/api/coach")]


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


async def test_coach_payloads_keep_every_contract_field(coach_owners, keel_file, keel_tables, monkeypatch):
    from src.api.coach import CoachThreadRead
    from src.coach.conversation import conversation_status
    from src.coach.journal import CoachImportReceipt
    from src.coach.keel_import import decode_keel_snapshot
    from src.runtime_plugins.coach_seam import coach_seam

    operator, _ = coach_owners
    journal = coach_seam.journal()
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

            imported = await body_of(
                "POST", "/api/coach/journal/import-keel",
                content=keel_file.read_bytes(), headers={"content-type": "application/octet-stream"},
            )
            assert imported == jsonable_encoder(
                CoachImportReceipt(disposition="imported", counts=decode_keel_snapshot(keel_tables).import_counts()),
            )

            await matches("/api/coach/journal/records/pn_1", "GET", await journal.read_record(operator, "pn_1"))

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
            moved = await body_of("POST", "/api/coach/journal/records/si_1/trash")

            snapshot = await body_of("GET", "/api/coach/journal/trash")
            expected_snapshot = await journal.list_trash(operator)
            assert snapshot == jsonable_encoder(expected_snapshot)
            by_document = {item.document.id: item for item in expected_snapshot.items}
            assert discarded == jsonable_encoder(by_document[discardable_id])
            assert moved == jsonable_encoder(by_document["si_1"])

            thread_item = next(item for item in expected_snapshot.items if item.collection == "threads")
            restored = await body_of(
                "POST", f"/api/coach/journal/trash/threads/{thread_item.document.id}/restore",
                json={"revision": thread_item.revision},
            )
            thread_view = await journal.thread_view(operator, "th_1", include_work_evidence=False)
            assert restored == jsonable_encoder(thread_view.thread)

            deleted = await body_of(
                "POST", "/api/coach/journal/trash/records/si_1/delete", json={"revision": 2, "confirmed": True},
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

            version = await body_of("GET", "/api/coach/journal/records/wn_1/version")
            assert version == jsonable_encoder(await journal.record_view(operator, "wn_1"))
            updated = await body_of(
                "PUT", "/api/coach/journal/records/wn_1",
                json={"type": "win", "title": "Renamed win", "status": "logged",
                      "expected_revision": version["revision"]},
            )
            assert updated == jsonable_encoder(await journal.record_view(operator, "wn_1"))
            history = await body_of("GET", "/api/coach/journal/records/wn_1/history")
            assert history == jsonable_encoder(await journal.record_history(operator, "wn_1"))

            practice = await body_of(
                "POST", "/api/coach/journal/records/pr_1/practice",
                json={"kind": "rehearsal", "note": "Rehearsed the rule"},
            )
            outcome = await body_of(
                "POST", "/api/coach/journal/records/pr_1/outcome",
                json={"worked": True, "note": "Held the hour"},
            )
            pr_1_history = await journal.record_history(operator, "pr_1")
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
