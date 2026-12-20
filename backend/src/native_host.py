"""Native host production serving (#1138): the built cockpit and the HTTPS-ingress gate.

``manage.sh -e prod host`` runs the backend on ``127.0.0.1`` behind an
operator-run HTTPS ingress on the same host (Caddy, nginx, Tailscale Serve).
The server (the managed worker, or the management-only server) trusts forwarded
headers only from loopback (``FORWARDED_ALLOW_IPS``), so ``scope["client"]`` is the real browser and ``scope["scheme"]``
is ``https``/``wss`` only for a request the ingress forwarded with
``X-Forwarded-Proto: https``.

Two pure ASGI middlewares, installed outermost by :func:`install_native_host`:

- :class:`HttpsIngressMiddleware` (``SERAPH_HOST_MODE=native``): ``/api`` and
  ``/ws`` requests that did not come through the HTTPS ingress are refused with
  the typed ``https_ingress_required``, so "no plain-HTTP production" holds in
  the server, not only in configuration. A forwarded request without
  ``X-Forwarded-For`` is refused with ``ingress_forwarded_for_required``, so a
  remote browser is never seen as the loopback peer. ``/health`` and the
  paired-edge daemon ingress (which authenticates with its node credential)
  are exempt. Cockpit responses forbid framing (CSP ``frame-ancestors`` and
  ``X-Frame-Options``).
- :class:`CockpitStaticMiddleware` (``SERAPH_FRONTEND_DIST``): serves
  ``index.html`` at ``/``, files under ``/assets/`` and other top-level files of
  the build, and ``index.html`` for any other ``GET`` outside ``/api``, ``/ws``,
  ``/health`` and the API docs. No login is needed (the bundle holds no
  secrets; the build passes only ``VITE_API_URL``) and it sits outside the
  interface gate, so the cockpit loads while the HTTP interface domain is
  blocked and can show its recovery banner. The Host allowlist still applies.

Neither keeps module-level state: each instance holds only its configuration.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
from typing import Any, Awaitable, Callable

import mimetypes

ASGIApp = Callable[[dict, Callable[[], Awaitable[dict]], Callable[[dict], Awaitable[None]]], Awaitable[None]]

NATIVE_HOST_MODE = "native"
HTTPS_INGRESS_REQUIRED = "https_ingress_required"
# A forwarded request must name its client: without X-Forwarded-For uvicorn
# keeps the loopback peer, and loopback-only routes would treat a remote
# browser as local.
FORWARDED_FOR_REQUIRED = "ingress_forwarded_for_required"
FRAME_HEADERS = ((b"content-security-policy", b"frame-ancestors 'none'"), (b"x-frame-options", b"DENY"))
# Paths the cockpit server never answers: the API, sockets, health and docs.
RESERVED_PREFIXES = ("/api/", "/ws/", "/docs/")
RESERVED_PATHS = frozenset({"/api", "/ws", "/health", "/docs", "/redoc", "/openapi.json"})
INDEX_CACHE = "no-cache"
ASSET_CACHE = "public, max-age=31536000, immutable"


def _gated_path(path: str) -> bool:
    return path in {"/api", "/ws"} or path.startswith(("/api/", "/ws/"))


def _paired_edge_exempt(scope: dict) -> bool:
    """The daemon's paired-edge ingress: POST, no browser cookie, node-credential authenticated."""
    from src.auth.middleware import (_NATIVE_NO_ORIGIN_PATHS, _PAIRED_EDGE_INGRESS_PATHS,
                                     _is_native_notification_receipt_path)
    if scope.get("type") != "http" or scope.get("method") != "POST":
        return False
    if any(name == b"cookie" for name, _value in scope.get("headers") or ()):
        return False
    path = scope.get("path", "")
    return (path in _PAIRED_EDGE_INGRESS_PATHS or path in _NATIVE_NO_ORIGIN_PATHS
            or _is_native_notification_receipt_path(path))


class HttpsIngressMiddleware:
    """Refuse ``/api`` and ``/ws`` requests that bypassed the loopback HTTPS ingress."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        kind = scope.get("type")
        if kind not in {"http", "websocket"} or not _gated_path(scope.get("path", "")):
            return await self.app(scope, receive, send)
        secure = scope.get("scheme") in {"https", "wss"}
        if _paired_edge_exempt(scope):
            return await self.app(scope, receive, send)
        code = HTTPS_INGRESS_REQUIRED
        if secure:
            forwarded_for = [value for name, value in scope.get("headers") or () if name == b"x-forwarded-for"]
            if any(value.strip() for value in forwarded_for):
                return await self.app(scope, receive, send)
            code = FORWARDED_FOR_REQUIRED
        if kind == "websocket":
            message = await receive()
            if message.get("type") == "websocket.connect":
                # Closing before accept reaches the client as an HTTP 403.
                await send({"type": "websocket.close", "code": 1008, "reason": code})
            return None
        message = ("Native production serves the API only through the configured HTTPS ingress."
                   if code == HTTPS_INGRESS_REQUIRED else
                   "The HTTPS ingress must set X-Forwarded-For so the backend sees the real client.")
        body = json.dumps({"detail": {
            "code": code, "automatic_retry": False, "recovery_action": "use_https_origin", "message": message}},
            separators=(",", ":")).encode()
        await send({"type": "http.response.start", "status": 403,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})
        return None


class CockpitStaticMiddleware:
    """Serve the built cockpit from ``dist`` for non-API ``GET``/``HEAD`` requests."""

    def __init__(self, app: ASGIApp, dist: str | os.PathLike[str]) -> None:
        self.app = app
        self.dist = Path(dist)

    def _file(self, relative: str) -> Path | None:
        """A regular, non-symlink, non-dot file strictly inside ``dist``, or ``None``."""
        parts = [part for part in relative.split("/") if part]
        if not parts or any(part in {".", ".."} or part.startswith(".") or "\\" in part or "\x00" in part
                            for part in parts):
            return None
        current = self.dist
        for part in parts:
            current = current / part
            try:
                metadata = current.lstat()
            except OSError:
                return None
            if stat.S_ISLNK(metadata.st_mode):
                return None
        return current if stat.S_ISREG(metadata.st_mode) else None

    def _response(self, path: str) -> tuple[Path, str] | None:
        if path.startswith("/assets/"):
            found = self._file(path)
            return (found, ASSET_CACHE) if found is not None else None
        if path not in {"/", "/index.html"}:
            found = self._file(path)
            if found is not None:
                return found, INDEX_CACHE
        index = self._file("index.html")
        return (index, INDEX_CACHE) if index is not None else None

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if (scope.get("type") != "http" or scope.get("method") not in {"GET", "HEAD"}
                or path in RESERVED_PATHS or path.startswith(RESERVED_PREFIXES)):
            return await self.app(scope, receive, send)
        from src.auth.middleware import validate_request_boundary
        headers = {name.decode("latin-1"): value.decode("latin-1") for name, value in scope.get("headers") or ()}
        if validate_request_boundary(host=headers.get("host", ""), origin=None, method="GET"):
            return await self._send_status(send, 403, "origin_forbidden")
        found = self._response(path)
        if found is None:
            return await self._send_status(send, 404, "cockpit_file_not_found")
        file, cache = found
        try:
            # Read in the loop: bundle files are small local files, and no
            # worker thread outlives the request (FileResponse would use one).
            body = file.read_bytes()
        except OSError:
            return await self._send_status(send, 404, "cockpit_file_not_found")
        content_type = mimetypes.guess_type(file.name)[0] or "application/octet-stream"
        if content_type.startswith("text/") or content_type in {"application/javascript", "image/svg+xml"}:
            content_type += "; charset=utf-8"
        await send({"type": "http.response.start", "status": 200, "headers": [
            (b"content-type", content_type.encode()), (b"content-length", str(len(body)).encode()),
            (b"cache-control", cache.encode()), (b"x-content-type-options", b"nosniff"), *FRAME_HEADERS]})
        await send({"type": "http.response.body", "body": b"" if scope.get("method") == "HEAD" else body})
        return None

    @staticmethod
    async def _send_status(send, status: int, code: str) -> None:
        body = json.dumps({"detail": {"code": code}}, separators=(",", ":")).encode()
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})


def install_native_host(app: Any, *, host_mode: str, frontend_dist: str) -> dict[str, bool]:
    """Add the native host middlewares outermost (call after every other ``add_middleware``).

    Only the composition guard (``runtime_plugins.application``, #1211) sits outside them: an
    application that is not composed serves nothing, the built cockpit included.
    """
    installed = {"https_ingress_required": False, "cockpit_static": False}
    if frontend_dist.strip():
        app.add_middleware(CockpitStaticMiddleware, dist=frontend_dist.strip())
        installed["cockpit_static"] = True
    if host_mode.strip().lower() == NATIVE_HOST_MODE:
        app.add_middleware(HttpsIngressMiddleware)
        installed["https_ingress_required"] = True
    return installed


__all__ = ["ASSET_CACHE", "FORWARDED_FOR_REQUIRED", "FRAME_HEADERS", "CockpitStaticMiddleware", "HTTPS_INGRESS_REQUIRED", "HttpsIngressMiddleware",
           "INDEX_CACHE", "NATIVE_HOST_MODE", "install_native_host"]
