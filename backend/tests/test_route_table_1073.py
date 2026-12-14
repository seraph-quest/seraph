"""Every registered route is visible in ``app.routes`` and passes every request gate (#1073).

FastAPI 0.137 nests included routers: ``app.routes`` then holds a few opaque
entries, so a walk over it skips most of the API, and the first request builds
every route on the event loop. ``pyproject.toml`` keeps the flat release. These
tests fail on a nested one, and they drive each registered route's path through
the real middleware stack, so a route no gate sees is a failure here.
"""
from __future__ import annotations

import re

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.routing import WebSocketRoute

from config.settings import settings
from tests.support.application import serving_app
from src.auth.middleware import _PAIRED_EDGE_INGRESS_PATHS, _PUBLIC_PATHS
from src.runtime_plugins import capability_seams
from src.runtime_plugins.adapters import AdapterBlock, adapter_gate, route_adapter_domain
from src.runtime_plugins.interfaces import (
    WEBSOCKET_BLOCKED_CODE, WEBSOCKET_DOMAIN, InterfaceBlock, interface_gate, route_domain)
# serving_app() registers the other seams; the composition imports these two.
from src.runtime_plugins.connectors_seam import connectors_seam  # noqa: F401 - registers the seam
from src.runtime_plugins.github_seam import github_seam  # noqa: F401 - registers the seam
from src.runtime_plugins.ownership import CAPABILITY_SEAM_DOMAINS

ORIGIN = "http://localhost:3001"
REACHED = 299  # the stub router's answer: no gate stopped the request

# Routers included by another router, so two levels below the app.
NESTED = {
    ("POST", "/api/capabilities/calendar/reschedule/operations/preview"),
    ("POST", "/api/capabilities/github/activity/collect"),
    ("POST", "/api/capabilities/github/project-source/sync"),
    ("POST", "/api/capabilities/github/jobs/{job_id}/execute"),
}


async def _stub_router(scope, receive, send):
    """Stands in for the routers, so no handler runs whatever a gate lets through."""
    assert scope["type"] == "http"
    await send({"type": "http.response.start", "status": REACHED, "headers": []})
    await send({"type": "http.response.body", "body": b""})


async def _connect(app, path: str) -> list[dict]:
    """Open one WebSocket with no credentials; return every message the app sent."""
    sent = []

    async def receive():
        return {"type": "websocket.connect"}

    async def send(message):
        sent.append(message)

    await app({"type": "websocket", "path": _concrete(path), "query_string": b"", "scheme": "ws",
               "headers": [(b"host", b"test"), (b"origin", ORIGIN.encode())],
               "client": ("127.0.0.1", 1), "server": ("test", 80), "subprotocols": []}, receive, send)
    return sent


def _concrete(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "x", path)


@pytest.fixture
def gated(monkeypatch):
    """(app with its real middleware over a stub router, every HTTP (method, path), every socket path)."""
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", "test,localhost,127.0.0.1")
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", ORIGIN)
    app = serving_app()
    http = {(method, route.path) for route in app.routes if not isinstance(route, WebSocketRoute)
            for method in route.methods}
    sockets = {route.path for route in app.routes if isinstance(route, WebSocketRoute)}
    assert NESTED <= http and sockets
    app.router = _stub_router
    return app, http, sockets


async def _statuses(app, http) -> dict[tuple[str, str], int]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return {(method, path): (await client.request(method, _concrete(path), headers={"origin": ORIGIN})).status_code
                for method, path in sorted(http)}


def test_route_walk_sees_every_operation_in_the_openapi_schema():
    app = serving_app()
    # The schema is FastAPI's own view of what it serves, independent of the walk.
    served = {(method.upper(), path) for path, item in app.openapi()["paths"].items() for method in item}
    walked = {(method, route.path_format) for route in app.routes if getattr(route, "include_in_schema", False)
              for method in route.methods}
    assert walked == served
    assert NESTED <= walked


@pytest.mark.asyncio
async def test_authentication_stops_every_api_route_but_the_listed_exceptions(gated, async_db, monkeypatch):
    app, http, _sockets = gated
    monkeypatch.setattr(settings, "operator_auth_secret", "route-table-test-secret")
    statuses = await _statuses(app, http)
    open_paths = {path for (_method, path), status in statuses.items() if status == REACHED}
    assert {path for path in open_paths if path.startswith("/api")} == (
        (_PUBLIC_PATHS | _PAIRED_EDGE_INGRESS_PATHS) & {path for _method, path in http if path.startswith("/api")})
    assert {status for (_method, path), status in statuses.items() if path not in open_paths} <= {401, 403}
    assert all(statuses[key] == 401 for key in NESTED)


@pytest.mark.asyncio
async def test_every_websocket_route_refuses_an_unauthenticated_handshake(async_db, monkeypatch):
    """Sockets skip the HTTP auth middleware, so each handler must refuse before accepting."""
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", "test,localhost,127.0.0.1")
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", ORIGIN)
    app = serving_app()
    monkeypatch.setattr(settings, "operator_auth_secret", "route-table-test-secret")
    sockets = [route.path for route in app.routes if isinstance(route, WebSocketRoute)]
    assert sockets
    for path in sockets:
        sent = await _connect(app, path)
        assert [(message["type"], message.get("code")) for message in sent] == [("websocket.close", 4401)], path


@pytest.mark.asyncio
async def test_interface_gate_stops_every_route_of_a_blocked_domain(gated, monkeypatch):
    app, http, sockets = gated
    monkeypatch.setattr(interface_gate, "check", lambda domain: InterfaceBlock(domain, "blocked", "test_block"))
    statuses = await _statuses(app, http)
    for (method, path), status in statuses.items():
        assert status == (REACHED if route_domain(_concrete(path)) is None else 503), (method, path)
    assert all(statuses[key] == 503 for key in NESTED)
    for path in sockets:
        assert route_domain(_concrete(path), websocket=True) == WEBSOCKET_DOMAIN, path
        sent = await _connect(app, path)
        assert sent[-1]["type"] == "websocket.close" and sent[-1]["code"] == WEBSOCKET_BLOCKED_CODE, path


@pytest.mark.asyncio
async def test_adapter_gate_stops_every_route_of_a_blocked_domain(gated, monkeypatch):
    app, http, _sockets = gated
    # Optional capability seams have their own route matrix below. Keep them
    # ready here so only the adapter gate can stop the stub router.
    for seam in capability_seams._SEAMS.values():
        monkeypatch.setattr(seam, "evaluate", lambda: None)
    monkeypatch.setattr(adapter_gate, "check", lambda domain: AdapterBlock(domain, "blocked", "test_block"))
    expected = {key: 503 if route_adapter_domain(_concrete(key[1])) else REACHED for key in http}
    assert 503 in expected.values()
    assert await _statuses(app, http) == expected


@pytest.mark.asyncio
async def test_capability_seams_stop_every_gated_route_when_blocked(gated, monkeypatch):
    app, http, _sockets = gated
    assert set(capability_seams._SEAMS) == set(CAPABILITY_SEAM_DOMAINS)
    for seam in capability_seams._SEAMS.values():
        monkeypatch.setattr(seam, "evaluate", lambda seam=seam: seam._blocked("capability_not_activated"))
    expected = {}
    for method, path in http:
        seam = capability_seams.seam_for_path(_concrete(path))
        expected[method, path] = REACHED if seam is None or seam.exempt(method, _concrete(path)) else 503
    assert await _statuses(app, http) == expected
    # Fixed expectations, not the seams' own classification: these nested routes are gated.
    assert {expected[key] for key in NESTED} == {503}
