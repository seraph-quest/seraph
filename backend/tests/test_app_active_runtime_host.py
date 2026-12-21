"""Regression tests for src.app._active_runtime_host binding resolution."""

from __future__ import annotations

import importlib
import sys

import src as src_package
from src.runtime_plugins import bridge
from src.runtime_plugins.bridge import CordisHost
from src.runtime_plugins.native_host import native_host


def test_active_runtime_host_ignores_stale_import_time_cordis_host(monkeypatch):
    """If src.app was first imported while bridge.cordis_host was patched,
    _active_runtime_host() must resolve the live bridge singleton once the
    patch exits, while still honoring explicit patches on src.app.cordis_host.
    """
    stale_host = CordisHost()
    explicit_override = CordisHost()
    previous = sys.modules.pop("src.app", None)
    had_attr = hasattr(src_package, "app")
    previous_attr = getattr(src_package, "app", None)
    try:
        with monkeypatch.context() as import_ctx:
            import_ctx.setattr(bridge, "cordis_host", stale_host)
            reloaded = importlib.import_module("src.app")
            # Inside import_ctx, bridge.cordis_host is stale_host (inactive),
            # so NATIVE mode selects native_host.
            assert reloaded._active_runtime_host() is native_host

        # After import_ctx exits, bridge.cordis_host is restored while
        # reloaded.cordis_host still points at stale_host.
        assert reloaded.cordis_host is stale_host
        assert reloaded._active_runtime_host() is native_host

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
