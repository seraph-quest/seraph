"""The test process's row defaults for the retired composition env flags.

#1338-#1341: ``USE_DELEGATION``, ``SCREENSHOT_FOLDER_INGEST_ENABLED``,
``SCREENSHOT_OBSERVATION_DIGEST_ENABLED`` and ``END_OF_DAY_REPORT_ENABLED``
are retired like ``SCHEDULER_ENABLED`` (below): their settings are never read.
A test that needs one of those rows at a non-default value calls
``set_row_default(monkeypatch, ROW, value)`` (``set_delegation_default`` for
the delegation row). The real reader still runs, and a patch layer still wins
over it. Never assign the retired setting instead: the value is not read, and
boot compares an explicitly set value with the row default, so a non-default
one refuses boot with ``env_flag_retired``. The autouse ``retired_env_settings_untouched``
fixture fails such a test at teardown.

The scheduler (#1337):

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
from unittest.mock import patch

from src.runtime_plugins import profiles

# The reviewed row, captured before any test replaces it.
CATALOGUE_SCHEDULER_ROW = profiles.PATCH_ROWS[profiles.SCHEDULER_ROW]


# The env settings of every retired row other than the scheduler, whose seam is below.
RETIRED_ROW_SETTINGS = {row_id: row.env_setting for row_id, row in profiles.PATCH_ROWS.items()
                        if row.env_stage == "retired" and row_id != profiles.SCHEDULER_ROW}


def set_row_default(monkeypatch, row_id: str, value: bool) -> None:
    """A retired row's value for this test when no patch layer sets it."""
    assert row_id in RETIRED_ROW_SETTINGS, f"{row_id} is not a retired row with a test seam"
    monkeypatch.setitem(profiles.PATCH_ROWS, row_id,
                        dataclasses.replace(profiles.PATCH_ROWS[row_id], default=bool(value)))


def set_delegation_default(monkeypatch, enabled: bool) -> None:
    """The ``seraph.delegation.v1#enabled`` row for this test (USE_DELEGATION is retired, #1338)."""
    set_row_default(monkeypatch, profiles.DELEGATION_ROW, enabled)


def row_default(row_id: str, value: bool):
    """``set_row_default`` as a context manager, for ``with`` blocks."""
    assert row_id in RETIRED_ROW_SETTINGS, f"{row_id} is not a retired row with a test seam"
    return patch.dict(profiles.PATCH_ROWS,
                      {row_id: dataclasses.replace(profiles.PATCH_ROWS[row_id], default=bool(value))})


def delegation_default(enabled: bool):
    """The delegation row's default inside a ``with`` block (USE_DELEGATION is retired, #1338)."""
    return row_default(profiles.DELEGATION_ROW, enabled)


def set_scheduler_default(monkeypatch, enabled: bool) -> None:
    """The scheduler row's value for this test when no patch layer sets it."""
    monkeypatch.setitem(profiles.PATCH_ROWS, profiles.SCHEDULER_ROW,
                        dataclasses.replace(CATALOGUE_SCHEDULER_ROW, default=bool(enabled)))


def use_catalogue_scheduler_default(monkeypatch) -> None:
    """Keep the reviewed scheduler row (default on) for this test."""
    monkeypatch.setitem(profiles.PATCH_ROWS, profiles.SCHEDULER_ROW, CATALOGUE_SCHEDULER_ROW)


__all__ = ["CATALOGUE_SCHEDULER_ROW", "RETIRED_ROW_SETTINGS", "delegation_default", "row_default",
           "set_delegation_default", "set_row_default",
           "set_scheduler_default", "use_catalogue_scheduler_default"]
