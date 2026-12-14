"""Autouse settings isolation plugin (#1219, #1533).

Registered by the root ``tests/conftest.py``. Before every test it snapshots
the shared ``config.settings.settings`` object; after the test, once every
fixture finalizer (``monkeypatch`` undo included) has run, it restores it in
place. So a direct ``settings.x = ...`` assignment, or an in-place change to a
nested settings model, in a test or fixture cannot leak into the next test.
This also undoes settings changes made by a module-, class- or session-scoped
fixture: such a fixture must set them per test instead.

It lives in its own module so its meta-test can load it alone in a pytester
subprocess, where a deliberately leaky test never touches this process.
"""
from __future__ import annotations

import copy

import pytest
from pydantic_settings import BaseSettings

from config.settings import settings

_SETTINGS_SNAPSHOT_KEY = pytest.StashKey[dict]()

# Not a settings field name, so it never collides with one.
_FIELDS_SET_KEY = "__pydantic_fields_set__"


def snapshot_settings(target: BaseSettings = settings) -> dict:
    """Return a deep copy of ``target``'s field values and fields-set."""
    snapshot = copy.deepcopy(target.__dict__)
    snapshot[_FIELDS_SET_KEY] = set(target.__pydantic_fields_set__)
    return snapshot


def restore_settings(snapshot: dict, target: BaseSettings = settings) -> None:
    """Return ``target`` (the shared settings object by default) to ``snapshot``, in place."""
    # The top-level ``__pydantic_fields_set__`` is restored too: boot reads
    # ``settings.model_fields_set`` to find the composition env flags the
    # environment set (``profiles.explicit_env_values``), and an attribute
    # assignment adds to it. Nested models such as ``repo_sandbox`` are
    # restored whole, so their own fields-set comes back.
    snapshot = dict(snapshot)
    fields_set = snapshot.pop(_FIELDS_SET_KEY, None)
    if fields_set is not None:
        object.__setattr__(target, "__pydantic_fields_set__", set(fields_set))
    current = target.__dict__
    for name in [name for name in current if name not in snapshot]:
        del current[name]
    for name, value in snapshot.items():
        if name not in current or current[name] != value:
            current[name] = value


@pytest.hookimpl(wrapper=True)
def pytest_runtest_setup(item):
    # Taken before any fixture runs, so the restore below returns the shared
    # settings object to exactly its pre-test state.
    item.stash[_SETTINGS_SNAPSHOT_KEY] = snapshot_settings()
    return (yield)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item, nextitem):
    try:
        return (yield)
    finally:
        # Runs after every fixture finalizer, including ``monkeypatch`` undo.
        snapshot = item.stash.get(_SETTINGS_SNAPSHOT_KEY, None)
        if snapshot is not None:
            # Items live for the whole session; do not keep every test's copy.
            del item.stash[_SETTINGS_SNAPSHOT_KEY]
            restore_settings(snapshot)
