"""Regression tests for src.app._active_runtime_host binding resolution."""

from __future__ import annotations

import importlib
import sys
from types import SimpleNamespace

import src as src_package
from src.runtime_plugins import bridge
from src.runtime_plugins.bridge import CordisHost, canonical_cordis_host
from src.runtime_plugins.native_host import native_host


def test_active_runtime_host_ignores_stale_import_time_cordis_host(monkeypatch):
    """If src.app was first imported while bridge.cordis_host was patched,
    _active_runtime_host() must resolve bridge's canonical singleton once the
    patch exits, ignore post-import proof-only bridge.cordis_host stubs, and
    still honor explicit patches on src.app.cordis_host.
    """
    stale_host = CordisHost()
    proof_stub = SimpleNamespace()
    explicit_override = CordisHost()
    previous = sys.modules.pop("src.app", None)
    had_attr = hasattr(src_package, "app")
    previous_attr = getattr(src_package, "app", None)
    try:
        with monkeypatch.context() as import_ctx:
            import_ctx.setattr(bridge, "cordis_host", stale_host)
            reloaded = importlib.import_module("src.app")
            assert reloaded.cordis_host is stale_host
            assert reloaded._active_runtime_host() is canonical_cordis_host()

        # After import_ctx exits, bridge.cordis_host is restored while
        # reloaded.cordis_host still points at stale_host.
        assert reloaded.cordis_host is stale_host
        assert reloaded._active_runtime_host() is native_host

        # Post-import proof-only bridge.cordis_host stubs (shard 7) must never
        # be adopted by /api/runtime/status.
        with monkeypatch.context() as stub_ctx:
            stub_ctx.setattr(bridge, "cordis_host", proof_stub)
            assert reloaded._active_runtime_host() is canonical_cordis_host()
            assert reloaded._active_runtime_host() is not proof_stub

        with monkeypatch.context() as override_ctx:
            override_ctx.setattr(reloaded, "cordis_host", explicit_override)
            assert reloaded._active_runtime_host() is explicit_override

        assert reloaded._active_runtime_host() is native_host
    finally:
        if previous is not None:
            sys.modules["src.app"] = previous
        else:
            sys.modules.pop("src.app", None)
        if had_attr:
            setattr(src_package, "app", previous_attr)
        elif hasattr(src_package, "app"):
            delattr(src_package, "app")


def test_application_resolved_cordis_host_ignores_stale_import_binding(monkeypatch):
    """application._resolved_cordis_host() must fall back to bridge's canonical
    singleton when imported under a bridge.cordis_host patch, while honoring
    explicit application.cordis_host overrides.
    """
    stale_host = CordisHost()
    explicit_override = CordisHost()
    import src.runtime_plugins as rp_pkg

    previous = sys.modules.pop("src.runtime_plugins.application", None)
    had_attr = hasattr(rp_pkg, "application")
    previous_attr = getattr(rp_pkg, "application", None)
    try:
        with monkeypatch.context() as import_ctx:
            import_ctx.setattr(bridge, "cordis_host", stale_host)
            reloaded = importlib.import_module("src.runtime_plugins.application")
            assert reloaded.cordis_host is stale_host
            assert reloaded._resolved_cordis_host() is canonical_cordis_host()

        assert reloaded.cordis_host is stale_host
        assert reloaded._resolved_cordis_host() is canonical_cordis_host()

        with monkeypatch.context() as override_ctx:
            override_ctx.setattr(reloaded, "cordis_host", explicit_override)
            assert reloaded._resolved_cordis_host() is explicit_override

        assert reloaded._resolved_cordis_host() is canonical_cordis_host()
    finally:
        if previous is not None:
            sys.modules["src.runtime_plugins.application"] = previous
        else:
            sys.modules.pop("src.runtime_plugins.application", None)
        if had_attr:
            setattr(rp_pkg, "application", previous_attr)
        elif hasattr(rp_pkg, "application"):
            delattr(rp_pkg, "application")
