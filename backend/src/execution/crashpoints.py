"""Named crash points for restart-recovery tests (#1063, ADR-043).

Production code calls ``reached(name)`` at a point where a crash leaves a
distinct durable state. In production nothing is installed and the call does
nothing. A test harness installs a hook (``installed``) that, for example,
writes the name to a pipe and blocks so the test can SIGKILL the process at
exactly that point; no ``except`` or ``finally`` of the code under test runs.

Only names in ``CRASHPOINTS`` are accepted, so a typo fails loudly instead of
silently never pausing.
"""
from __future__ import annotations

from contextlib import contextmanager
from typing import Callable, Iterator

CRASHPOINTS = frozenset({
    "repo.intent_committed",
    "repo.registration_committed_before_ack",
    "repo.completion_verified_before_record",
    "publication.local_started",
    "publication.remote_intent_recorded",
    "publication.remote_succeeded_before_readback",
})

_HOOK: Callable[[str], None] | None = None


def reached(name: str) -> None:
    """Mark a crash point; a no-op unless a test installed a hook."""
    if name not in CRASHPOINTS:
        raise ValueError("unknown_crashpoint")
    hook = _HOOK
    if hook is not None:
        hook(name)


@contextmanager
def installed(hook: Callable[[str], None]) -> Iterator[None]:
    """Install ``hook`` for the duration of the block, then restore the previous one."""
    global _HOOK
    previous = _HOOK
    _HOOK = hook
    try:
        yield
    finally:
        _HOOK = previous


__all__ = ["CRASHPOINTS", "installed", "reached"]
