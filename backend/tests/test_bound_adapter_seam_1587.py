"""#1587: the bound adapter operation/seam wiring is invariant and fail closed.

Two drift paths are closed here, with deterministic, database-free tests:

* every key of ``bound_adapters.OPERATIONS`` resolves to exactly one seam module
  declaring it in ``ADAPTER_OPERATIONS``, and no declared operation falls outside
  ``OPERATIONS``; the declaring modules are derived by an ``ast`` scan of
  ``src/runtime_plugins``, not a hardcoded list;
* an operation listed in ``OPERATIONS`` that no seam declares, or that two seams
  declare, is refused with a typed block instead of running without a
  capability-seam gate; ``validate_arguments`` fails loudly for a future
  operation without its own branch instead of silently validating it as a send.

The seam tests (#1333/#1334) and the bound adapter vertical (#1092) are unchanged;
this file adds the wiring invariant and the fail-closed refusals.
"""
from __future__ import annotations

import ast
import importlib
from pathlib import Path

import pytest

from src.runtime_plugins import bound_adapters
from src.runtime_plugins.dispatch import NativeServiceBlocked

SEAM_ROOT = Path(__file__).resolve().parents[1] / "src" / "runtime_plugins"


def _declaring_module_names() -> list[str]:
    """Every ``src/runtime_plugins`` module that declares ``ADAPTER_OPERATIONS`` (source scan)."""
    declaring = []
    for path in sorted(SEAM_ROOT.glob("*.py")):
        for node in ast.parse(path.read_text()).body:
            if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == "ADAPTER_OPERATIONS"
                                                    for target in node.targets):
                declaring.append(path.stem)
                break
    return declaring


def test_every_operation_resolves_to_exactly_one_declaring_seam():
    modules = [importlib.import_module(f"src.runtime_plugins.{name}") for name in _declaring_module_names()]
    assert modules, "no seam module declares ADAPTER_OPERATIONS"
    for operation in bound_adapters.OPERATIONS:
        declaring = [module for module in modules if operation in module.ADAPTER_OPERATIONS]
        assert len(declaring) == 1, (f"{operation} is declared by {[module.__name__ for module in declaring]} seam "
                                     "modules; every OPERATIONS key must resolve to exactly one")
        assert bound_adapters._operation_seam(operation) is declaring[0]
    declared = set().union(*(module.ADAPTER_OPERATIONS for module in modules))
    assert declared == set(bound_adapters.OPERATIONS), "a seam declares an operation bound_adapters does not list"


def test_an_unlisted_operation_still_resolves_to_no_seam():
    # The existing behaviour: an operation outside OPERATIONS has no seam check here.
    assert bound_adapters.operation_admission_check("calendar.unknown") is None


def test_a_listed_operation_without_a_declaring_seam_is_refused(monkeypatch):
    from src.runtime_plugins import mail_seam
    monkeypatch.setattr(mail_seam, "ADAPTER_OPERATIONS", frozenset())
    with pytest.raises(NativeServiceBlocked) as refused:
        bound_adapters.require_operation_seam("gmail.read_message")
    assert refused.value.reason_code == "native_adapter_seam_unregistered"
    with pytest.raises(NativeServiceBlocked) as refused:
        bound_adapters.operation_admission_check("gmail.read_message")
    assert refused.value.reason_code == "native_adapter_seam_unregistered"


def test_two_seams_declaring_one_operation_is_refused(monkeypatch):
    from src.runtime_plugins import mail_seam
    # calendar_seam declares calendar.read_events; the same operation in two seams
    # is ambiguous and fails closed.
    monkeypatch.setattr(mail_seam, "ADAPTER_OPERATIONS", frozenset({"calendar.read_events"}))
    with pytest.raises(NativeServiceBlocked) as refused:
        bound_adapters.require_operation_seam("calendar.read_events")
    assert refused.value.reason_code == "native_adapter_seam_ambiguous"


def test_the_send_branch_validates_its_exact_keys():
    arguments = {"reply_send_job_id": "job-1", "expected_reply_send_revision": 2}
    assert bound_adapters.validate_arguments(bound_adapters.SEND_OPERATION, arguments) == arguments
    with pytest.raises(NativeServiceBlocked) as refused:
        bound_adapters.validate_arguments(bound_adapters.SEND_OPERATION, {"reply_send_job_id": "job-1"})
    assert refused.value.reason_code == "native_adapter_arguments_invalid"


def test_a_future_operation_without_its_own_branch_fails_loudly(monkeypatch):
    # A fourth operation added to OPERATIONS without its own validation branch is
    # refused, never silently validated as a send (#1587).
    monkeypatch.setitem(bound_adapters.OPERATIONS, "gmail.future_operation", None)
    with pytest.raises(NativeServiceBlocked) as refused:
        bound_adapters.validate_arguments("gmail.future_operation",
                                          {"reply_send_job_id": "job-1", "expected_reply_send_revision": 1})
    assert refused.value.reason_code == "native_adapter_operation_unknown"