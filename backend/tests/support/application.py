"""Applications for in-process tests (#1211).

``create_app()`` is a pure factory, and an application that was never
composed answers every request with ``503 application_not_composed``. Most
tests call routes in process without the full composition (they attach the
gates they need themselves, see the ``client`` fixture), so they use
``serving_app()``: the same application, marked as served for a test.

A test that wants the real composition (lease, providers, services) enters
``runtime_plugins.application.compose_application(app)`` itself, or uses
``composed_app()`` when a ``TestClient`` context should run it.
"""
from __future__ import annotations

TEST_COMPOSITION = "test"


def serving_app():
    """``create_app()``, marked as served for an in-process test; nothing is started."""
    from src.app import create_app
    app = create_app()
    app.state.composition = TEST_COMPOSITION
    return app


def composed_app():
    """``create_app()`` whose ``TestClient`` context runs the real composition (as the worker entry does)."""
    from src.app import create_app
    from src.runtime_plugins.application import compose_application
    app = create_app()
    app.router.lifespan_context = compose_application
    return app


__all__ = ["TEST_COMPOSITION", "composed_app", "serving_app"]
