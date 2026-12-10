"""#1366: ``execute_code`` is a consumer of the sandbox seam ``seraph.sandbox.v1``.

Its provider is the snekbox HTTP sandbox, not a local child, but it runs
arbitrary code with the same execution authority as ``run_command``, so the
seam admits it. One seam check per call, at the admitting point:

* approval-wrapped: inside the approval's consuming transaction, so a refusal
  leaves the approval approved and unconsumed;
* authority-wrapped: the last step before the call;
* unwrapped (a direct call, the ``shell_execute`` alias): in
  ``run_sandboxed_code`` right before the HTTP request.

A refusal sends no request to the sandbox and is rendered or raised as the
typed ``sandbox_capability_unavailable`` refusal; admitted work is not asked
again and runs to the end even if the seam closes after admission.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.runtime_plugins.capability_seams import SeamActivation, SeamBlock
from src.runtime_plugins.ownership import SANDBOX_DOMAIN, legacy_composition_digest
from src.runtime_plugins.sandbox_seam import (SPAWNING_TOOLS, UNAVAILABLE_CODE, SandboxCapabilityUnavailable,
                                              sandbox_seam, withhold_spawning_tools)
from src.tools import shell_tool
from src.tools.execute_code_tool import execute_code
from src.tools.shell_tool import shell_execute

# The wrapper paths and the integration audit reach the database (#1222).
pytestmark = pytest.mark.usefixtures("db")

_REFUSAL = "Error: sandbox capability is unavailable (capability_owner_blocked)."


def _block(reason: str = "capability_owner_blocked") -> None:
    sandbox_seam.phase = "attached"
    sandbox_seam.block = SeamBlock(SANDBOX_DOMAIN, "Sandbox capability", "blocked", reason)


def _open() -> None:
    """Attached and active under the default legacy owner."""
    sandbox_seam.phase = "attached"
    sandbox_seam.block = None
    sandbox_seam.activation = SeamActivation(SANDBOX_DOMAIN, "legacy", 1, legacy_composition_digest(SANDBOX_DOMAIN),
                                             "python", None)


@pytest.fixture
def sandbox_http(monkeypatch):
    """A fake snekbox: records every request; constructing the client is the call."""
    requests: list[dict] = []

    class ClientFactory:  # a class, so a module subclassing httpx.Client still imports
        def __new__(cls, *args, **kwargs):
            response = MagicMock()
            response.json.return_value = {"stdout": "ran\n", "returncode": 0}
            response.raise_for_status = MagicMock()

            def post(url, json):
                requests.append({"url": url, "json": json})
                return response
            client = MagicMock()
            client.__enter__ = MagicMock(return_value=SimpleNamespace(post=post))
            client.__exit__ = MagicMock(return_value=False)
            return client
    monkeypatch.setattr(shell_tool.httpx, "Client", ClientFactory)
    return requests


def _principal():
    from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal
    return TrustPrincipal(principal_id="operator:test", principal_type=PrincipalType.OPERATOR,
                          grants=(AuthorityGrant.CAPABILITY_EXECUTE,), session_id="s1")


async def _approval_status(approval_id: str) -> str:
    from sqlalchemy import select
    from src.db.engine import get_session
    from src.db.models import ApprovalRequest
    async with get_session() as session:
        return (await session.execute(select(ApprovalRequest.status).where(
            ApprovalRequest.id == approval_id))).scalar_one()


# ------------------------------------------------------------------ registry

def test_execute_code_is_withheld_from_the_tool_set_while_the_seam_is_down():
    tools = [SimpleNamespace(name=name) for name in ("execute_code", "read_file", "stop_process")]
    assert "execute_code" in SPAWNING_TOOLS
    assert withhold_spawning_tools(tools) == tools  # unmanaged: unchanged
    _block()
    assert [tool.name for tool in withhold_spawning_tools(tools)] == ["read_file", "stop_process"]


# ------------------------------------------------------------------ unwrapped calls

def test_a_direct_call_is_refused_before_any_sandbox_request(sandbox_http):
    _block()
    assert execute_code('print("x")') == _REFUSAL
    assert shell_execute('print("x")') == _REFUSAL
    assert sandbox_http == []


def test_a_direct_call_is_admitted_once_and_runs(sandbox_http, monkeypatch):
    checks = []
    original = sandbox_seam.evaluate
    monkeypatch.setattr(sandbox_seam, "evaluate", lambda: checks.append(1) or original())
    _open()
    assert execute_code('print("x")') == "ran\n"
    assert checks == [1] and [item["json"] for item in sandbox_http] == [{"input": 'print("x")'}]


def test_validation_refusals_precede_the_seam_and_ask_it_nothing(sandbox_http, monkeypatch):
    checks = []
    monkeypatch.setattr(sandbox_seam, "evaluate", lambda: checks.append(1))
    assert execute_code("x", language="bash").startswith("Error: Only 'python'")
    assert checks == [] and sandbox_http == []


def test_the_refusal_is_the_typed_seam_refusal():
    _block("cordis_boot_proof_missing")
    admit = shell_tool.sandbox_call_admission({"code": "x"})
    with pytest.raises(SandboxCapabilityUnavailable) as refused:
        admit()
    assert (refused.value.code, refused.value.reason) == (UNAVAILABLE_CODE, "cordis_boot_proof_missing")


# ------------------------------------------------------------------ wrapped calls

def test_an_authority_wrapped_call_is_admitted_at_the_wrapper(sandbox_http):
    from src.approval.runtime import reset_runtime_context, set_runtime_context
    from src.tools.approval import AuthorityTool
    wrapped = AuthorityTool(execute_code)
    tokens = set_runtime_context("s1", "off", trust_principal=_principal())
    try:
        _block()
        with pytest.raises(SandboxCapabilityUnavailable):
            wrapped(code='print("refused")')
        assert sandbox_http == []
        _open()
        assert wrapped(code='print("admitted")') == "ran\n"
        assert [item["json"] for item in sandbox_http] == [{"input": 'print("admitted")'}]
    finally:
        reset_runtime_context(tokens)


def test_an_approved_call_refused_inside_the_consume_transaction_keeps_its_approval(sandbox_http):
    from src.approval.exceptions import ApprovalRequired
    from src.approval.repository import approval_repository
    from src.approval.runtime import reset_runtime_context, set_runtime_context
    from src.tools.approval import wrap_tools_with_forced_approval
    wrapped = wrap_tools_with_forced_approval([execute_code])[0]
    tokens = set_runtime_context("s1", "off", trust_principal=_principal())
    try:
        with pytest.raises(ApprovalRequired) as pending:
            wrapped(code='print("x")')
        approval_id = pending.value.approval_id
        assert asyncio.run(approval_repository.resolve(approval_id, "approved")) is not None
        _block()
        with pytest.raises(SandboxCapabilityUnavailable):
            wrapped(code='print("x")')
        # Refused inside the transaction: never consumed, no sandbox request.
        assert asyncio.run(_approval_status(approval_id)) == "approved" and sandbox_http == []
        _open()
        assert wrapped(code='print("x")') == "ran\n"
        assert asyncio.run(_approval_status(approval_id)) == "consumed"
        assert [item["json"] for item in sandbox_http] == [{"input": 'print("x")'}]
    finally:
        reset_runtime_context(tokens)


def test_an_admitted_call_is_checked_once_and_runs_to_the_end_after_the_seam_closes(sandbox_http, monkeypatch):
    from src.approval.exceptions import ApprovalRequired
    from src.approval.repository import approval_repository
    from src.approval.runtime import reset_runtime_context, set_runtime_context
    from src.tools.approval import wrap_tools_with_forced_approval
    wrapped = wrap_tools_with_forced_approval([execute_code])[0]
    checks = []

    def evaluate():
        # The first check admits; the seam closes at once after it.
        checks.append(1)
        if len(checks) == 1:
            return None
        return SeamBlock(SANDBOX_DOMAIN, "Sandbox capability", "blocked", "capability_owner_blocked")
    tokens = set_runtime_context("s1", "off", trust_principal=_principal())
    try:
        with pytest.raises(ApprovalRequired) as pending:
            wrapped(code='print("x")')
        approval_id = pending.value.approval_id
        assert asyncio.run(approval_repository.resolve(approval_id, "approved")) is not None
        monkeypatch.setattr(sandbox_seam, "evaluate", evaluate)
        assert wrapped(code='print("x")') == "ran\n"
        assert checks == [1] and len(sandbox_http) == 1
        assert asyncio.run(_approval_status(approval_id)) == "consumed"
        # The admission is spent with its invocation: the next unwrapped call asks the seam again.
        assert execute_code('print("y")') == _REFUSAL and checks == [1, 1] and len(sandbox_http) == 1
    finally:
        reset_runtime_context(tokens)
