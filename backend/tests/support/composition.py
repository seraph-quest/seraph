"""The test process's scheduler default (#1337).

``SCHEDULER_ENABLED`` is retired: production reads only the
``seraph.scheduler.v1#enabled`` patch row, whose catalogue default is on.
Tests used to keep the scheduler off by setting the env var in the root
conftest. That default lives here now, as a test-only seam: the autouse
``test_scheduler_default`` fixture in ``tests/conftest.py`` replaces the row's
catalogue default with ``False`` for the test, through ``monkeypatch``, so the
real reader (``profiles.scheduler_enabled``) still runs and a patch layer still
wins over it.

A test that needs the scheduler on calls ``set_scheduler_default(monkeypatch,
True)``. Never assign ``settings.scheduler_enabled`` instead: the value is not
read, and boot compares an explicitly set value with this test default, so
``True`` would refuse boot with ``env_flag_retired`` here although it is the
production default. The autouse fixture fails such a test at teardown.

A test of the catalogue itself requests the ``catalogue_scheduler_default``
fixture, which keeps the reviewed row unchanged.
"""
from __future__ import annotations

import dataclasses

from src.runtime_plugins import profiles

# The reviewed row, captured before any test replaces it.
CATALOGUE_SCHEDULER_ROW = profiles.PATCH_ROWS[profiles.SCHEDULER_ROW]


def set_scheduler_default(monkeypatch, enabled: bool) -> None:
    """The scheduler row's value for this test when no patch layer sets it."""
    monkeypatch.setitem(profiles.PATCH_ROWS, profiles.SCHEDULER_ROW,
                        dataclasses.replace(CATALOGUE_SCHEDULER_ROW, default=bool(enabled)))


def use_catalogue_scheduler_default(monkeypatch) -> None:
    """Keep the reviewed scheduler row (default on) for this test."""
    monkeypatch.setitem(profiles.PATCH_ROWS, profiles.SCHEDULER_ROW, CATALOGUE_SCHEDULER_ROW)


__all__ = ["CATALOGUE_SCHEDULER_ROW", "set_scheduler_default", "use_catalogue_scheduler_default"]
