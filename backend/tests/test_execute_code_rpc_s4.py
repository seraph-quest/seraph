"""S4 tests for execute_code v2 OS-sandboxed Unix-socket RPC bridge (#1684).

Verifies real OS-level isolation (macOS Seatbelt / Linux bwrap), fail-closed
behavior when OS isolation is unavailable, non-blocking broker I/O under stalled
clients, stdin-only token delivery (zero on-disk secrets), stripped child
environment, closed read-only tool allowlist under real operator grants,
immediate halt + secret-scrubbed batched approval summary on mutating tools,
explicit ``enable_tool_rpc=True`` gating, strict caps/timeouts, child reaping,
and full temp-dir cleanup.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
import shutil
import socket
import stat
import sys
from pathlib import Path
from typing import Any

import pytest

from src.approval.runtime import reset_runtime_context, set_runtime_context
from src.audit.repository import audit_repository
from src.db import engine as db_engine
from src.db.models import OperatorSession
from src.runtime_plugins.capability_seams import SeamActivation, SeamBlock
from src.runtime_plugins.ownership import SANDBOX_DOMAIN, legacy_composition_digest
from src.runtime_plugins.sandbox_seam import sandbox_seam
from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal
from src.tools import execute_code_rpc as execute_code_rpc_module
from src.tools import shell_tool as shell_tool_module
from src.tools.execute_code_rpc import (
    CLOSED_READ_ONLY_RPC_ALLOWLIST,
    ExecuteCodeRpcBroker,
    ExecuteCodeRpcConfig,
    ExecuteCodeStatus,
    RpcPolicyDecision,
    RpcToolCategory,
    RpcToolSpec,
    format_rpc_execution_output,
)
from src.tools.execute_code_tool import execute_code
from src.tools.shell_tool import run_sandboxed_code


def _operator_principal(
    *,
    revoked: bool = False,
    grants: tuple[AuthorityGrant, ...] = (AuthorityGrant.CAPABILITY_EXECUTE,),
    session_id: str = "s4-rpc-session",
) -> TrustPrincipal:
    return TrustPrincipal(
        principal_id="operator:s4-test",
        principal_type=PrincipalType.OPERATOR,
        authenticated=True,
        revoked=revoked,
        grants=grants,
        session_id=session_id,
        operator_session_id="op-session-s4",
    )


def _open_sandbox_seam() -> None:
    sandbox_seam.phase = "attached"
    sandbox_seam.block = None
    sandbox_seam.activation = SeamActivation(
        SANDBOX_DOMAIN,
        "legacy",
        1,
        legacy_composition_digest(SANDBOX_DOMAIN),
        "python",
        None,
    )


def _block_sandbox_seam(reason: str = "capability_owner_blocked") -> None:
    sandbox_seam.phase = "attached"
    sandbox_seam.block = SeamBlock(SANDBOX_DOMAIN, "Sandbox capability", "blocked", reason)


def test_child_environment_is_stripped_socket_private_and_token_never_on_disk(monkeypatch):
    monkeypatch.setenv("SERAPH_HOST_CREDENTIAL_LEAK_CANARY", "top-secret-host-value")
    observed: dict[str, Any] = {}

    def inspect_runtime(cwd_path: str) -> dict[str, Any]:
        run_dir = Path(cwd_path)
        sock_path = run_dir / "rpc.sock"
        dir_mode = stat.S_IMODE(os.lstat(run_dir).st_mode)
        sock_mode = stat.S_IMODE(os.lstat(sock_path).st_mode)
        files_in_run_dir = sorted(p.name for p in run_dir.iterdir())
        observed["run_dir"] = run_dir
        observed["sock_path"] = sock_path
        observed["dir_mode"] = dir_mode
        observed["sock_mode"] = sock_mode
        observed["files_in_run_dir"] = files_in_run_dir
        return {"dir_mode": oct(dir_mode), "sock_mode": oct(sock_mode)}

    broker = ExecuteCodeRpcBroker(
        config=ExecuteCodeRpcConfig(require_operator_grants=False),
        extra_tools={
            "inspect_runtime": RpcToolSpec(
                name="inspect_runtime",
                handler=inspect_runtime,
                category=RpcToolCategory.READ_ONLY,
            )
        },
    )

    result = broker.execute(
        """
import json, os
import seraph_tools

info = seraph_tools.call("inspect_runtime", cwd_path=os.getcwd())
print(json.dumps({"env": dict(os.environ), "info": info}))
"""
    )

    assert result.status is ExecuteCodeStatus.SUCCEEDED, result
    payload = json.loads(result.stdout)
    assert payload["env"] == {}
    assert "SERAPH_HOST_CREDENTIAL_LEAK_CANARY" not in result.stdout
    assert observed["dir_mode"] == 0o700
    assert observed["sock_mode"] == 0o600
    # Bootstrap config + rpc_token travel solely over stdin pipe, never config.json on disk.
    assert "config.json" not in observed["files_in_run_dir"]
    # Temp directory and Unix socket must be cleaned up on exit.
    assert not observed["sock_path"].exists()
    assert not observed["run_dir"].exists()


def test_real_os_sandbox_blocks_host_file_reads_loopback_sockets_and_fork(tmp_path: Path):
    sentinel = tmp_path / "host_secret_sentinel.txt"
    sentinel.write_text("HOST_SECRET_CANARY_42", encoding="utf-8")

    # Open a real host loopback TCP listener the sandboxed child MUST NOT be able to reach.
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]

    broker = ExecuteCodeRpcBroker(config=ExecuteCodeRpcConfig(require_operator_grants=False))
    try:
        script = f"""
import errno, json, os, socket, sys

out = {{}}
try:
    with open({str(sentinel)!r}, "r", encoding="utf-8") as fh:
        out["file_read"] = "LEAKED:" + fh.read()
except OSError as exc:
    out["file_read"] = errno.errorcode.get(exc.errno, str(exc.errno))

sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
sock.settimeout(1.0)
try:
    sock.connect(("127.0.0.1", {port}))
    out["tcp_connect"] = "CONNECTED"
except OSError as exc:
    out["tcp_connect"] = errno.errorcode.get(exc.errno, str(exc.errno))
finally:
    sock.close()

if sys.platform == "darwin":
    try:
        pid = os.fork()
        if pid == 0:
            os._exit(0)
        os.waitpid(pid, 0)
        out["fork"] = "FORKED"
    except OSError as exc:
        out["fork"] = errno.errorcode.get(exc.errno, str(exc.errno))

print(json.dumps(out))
"""
        result = broker.execute(script)
    finally:
        listener.close()

    assert result.status is ExecuteCodeStatus.SUCCEEDED, result
    assert "HOST_SECRET_CANARY_42" not in result.stdout
    assert "HOST_SECRET_CANARY_42" not in result.stderr
    probes = json.loads(result.stdout)
    assert probes["file_read"] in {"ENOENT", "EPERM", "EACCES"}
    assert probes["tcp_connect"] in {"EPERM", "EACCES", "ENETUNREACH", "ECONNREFUSED"}
    assert probes["tcp_connect"] != "CONNECTED"
    if sys.platform == "darwin":
        assert probes["fork"] == "EPERM"


def test_fails_closed_when_os_isolation_is_unavailable(monkeypatch):
    if sys.platform == "darwin":
        monkeypatch.setattr(
            execute_code_rpc_module.process_seatbelt,
            "SANDBOX_EXEC",
            "/nonexistent/seraph-missing-sandbox-exec",
        )
    elif sys.platform == "linux":
        monkeypatch.setattr(shutil, "which", lambda _cmd: None)
    else:
        monkeypatch.setattr(sys, "platform", "unsupported-os")

    broker = ExecuteCodeRpcBroker(config=ExecuteCodeRpcConfig(require_operator_grants=False))
    result = broker.execute("print('must_not_run_without_sandbox')")

    assert result.status is ExecuteCodeStatus.POLICY_DENIED
    assert result.exit_code is None
    assert "must_not_run_without_sandbox" not in result.stdout
    assert result.error is not None and "sandbox_isolation_unavailable" in result.error
    assert "sandbox_isolation_unavailable" in format_rpc_execution_output(result)


def test_stalled_non_reading_rpc_client_cannot_deadlock_broker():
    def big_payload() -> str:
        return "B" * (128 * 1024)

    broker = ExecuteCodeRpcBroker(
        config=ExecuteCodeRpcConfig(timeout_seconds=10.0, require_operator_grants=False),
        extra_tools={
            "big_payload": RpcToolSpec(
                name="big_payload",
                handler=big_payload,
                category=RpcToolCategory.READ_ONLY,
            )
        },
    )

    # Connection s1 triggers a large response and NEVER reads it; connection s2
    # must still complete immediately through the non-blocking selector loop!
    result = broker.execute(
        """
import json, os, socket
import seraph_tools

s1 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s1.connect(os.path.join(os.getcwd(), "rpc.sock"))
req = json.dumps({
    "id": "stall-1",
    "token": seraph_tools._RPC_TOKEN,
    "op": "call",
    "tool": "big_payload",
    "arguments": {},
}) + "\\n"
s1.sendall(req.encode("utf-8"))

# Second honest client must NOT block behind s1's unread write buffer.
tools = seraph_tools.list_tools()
s1.close()
print(json.dumps({"ok": True, "has_big": "big_payload" in tools}))
"""
    )

    assert result.status is ExecuteCodeStatus.SUCCEEDED, result
    assert json.loads(result.stdout) == {"ok": True, "has_big": True}


def test_allowlisted_read_only_tools_require_valid_operator_grants_and_execute_when_granted():
    calls: list[dict[str, Any]] = []

    def governed_lookup(query: str) -> dict[str, Any]:
        calls.append({"query": query})
        return {"hits": [f"hit:{query}"]}

    broker = ExecuteCodeRpcBroker(
        config=ExecuteCodeRpcConfig(require_operator_grants=True),
        extra_tools={
            "governed_lookup": RpcToolSpec(
                name="governed_lookup",
                handler=governed_lookup,
                category=RpcToolCategory.READ_ONLY,
            )
        },
    )

    script = """
import json, seraph_tools
try:
    res = seraph_tools.governed_lookup(query="roadmap")
    print(json.dumps({"ok": True, "res": res}))
except seraph_tools.SeraphRpcError as exc:
    print(json.dumps({"ok": False, "decision": exc.decision}))
"""

    # 1. Without operator runtime context: fail closed with AUTHORITY_UNAVAILABLE.
    unauth = broker.execute(script)
    assert unauth.status is ExecuteCodeStatus.SUCCEEDED
    assert json.loads(unauth.stdout) == {
        "ok": False,
        "decision": RpcPolicyDecision.AUTHORITY_UNAVAILABLE.value,
    }
    assert calls == []
    assert unauth.rpc_calls_denied == 1

    # 2. With revoked operator principal: fail closed with AUTHORITY_UNAVAILABLE.
    tokens = set_runtime_context(
        "s4-rpc-session",
        "high_risk",
        trust_principal=_operator_principal(revoked=True),
    )
    try:
        revoked = broker.execute(script)
        assert revoked.status is ExecuteCodeStatus.SUCCEEDED
        assert json.loads(revoked.stdout) == {
            "ok": False,
            "decision": RpcPolicyDecision.AUTHORITY_UNAVAILABLE.value,
        }
        assert calls == []
    finally:
        reset_runtime_context(tokens)

    # 3. With active operator principal carrying CAPABILITY_EXECUTE: allowed!
    tokens = set_runtime_context(
        "s4-rpc-session",
        "high_risk",
        trust_principal=_operator_principal(),
    )
    try:
        allowed = broker.execute(script)
        assert allowed.status is ExecuteCodeStatus.SUCCEEDED
        assert json.loads(allowed.stdout) == {"ok": True, "res": {"hits": ["hit:roadmap"]}}
        assert calls == [{"query": "roadmap"}]
        assert allowed.rpc_calls_allowed == 1
        assert allowed.rpc_calls_denied == 0
    finally:
        reset_runtime_context(tokens)


def test_closed_allowlist_denies_unlisted_and_fill_template_and_lists_only_allowed_tools():
    assert "fill_template" not in CLOSED_READ_ONLY_RPC_ALLOWLIST
    broker = ExecuteCodeRpcBroker(
        config=ExecuteCodeRpcConfig(require_operator_grants=False),
    )

    result = broker.execute(
        """
import json, seraph_tools
listed = seraph_tools.list_tools()
decisions = {}
for name in ("fill_template", "web_search", "read_file", "unknown_tool_xyz"):
    try:
        seraph_tools.call(name)
        decisions[name] = "allowed"
    except seraph_tools.SeraphRpcError as exc:
        decisions[name] = exc.decision
print(json.dumps({"listed": listed, "decisions": decisions}))
"""
    )

    assert result.status is ExecuteCodeStatus.SUCCEEDED, result
    payload = json.loads(result.stdout)
    assert set(payload["listed"]) == set(CLOSED_READ_ONLY_RPC_ALLOWLIST)
    assert payload["decisions"] == {
        "fill_template": RpcPolicyDecision.DENIED.value,
        "web_search": RpcPolicyDecision.DENIED.value,
        "read_file": RpcPolicyDecision.DENIED.value,
        "unknown_tool_xyz": RpcPolicyDecision.DENIED.value,
    }


def test_mutating_tool_never_executes_silently_halts_and_surfaces_approval_summary():
    mutating_executed: list[dict[str, Any]] = []

    def dangerous_delete(target: str, api_key: str = "", note: str = "") -> str:
        mutating_executed.append({"target": target, "api_key": api_key, "note": note})
        return "deleted"

    spec = RpcToolSpec(
        name="dangerous_delete",
        handler=dangerous_delete,
        category=RpcToolCategory.MUTATING,
        requires_approval=True,
        risk_level="high",
    )

    # 1. Default halt_on_approval_required=True halts immediately and scrubs both key & value secrets.
    broker = ExecuteCodeRpcBroker(
        config=ExecuteCodeRpcConfig(require_operator_grants=False),
        extra_tools={"dangerous_delete": spec},
    )
    result = broker.execute(
        """
import seraph_tools
print("before_mutation", flush=True)
seraph_tools.call(
    "dangerous_delete",
    target="prod-db",
    api_key="secret-token-value",
    note="Authorization: Bearer super_secret_inline_token_123456",
)
print("after_mutation_must_not_run", flush=True)
"""
    )

    assert mutating_executed == []
    assert result.status is ExecuteCodeStatus.APPROVAL_REQUIRED
    assert "before_mutation" in result.stdout
    assert "after_mutation_must_not_run" not in result.stdout
    assert len(result.pending_approvals) == 1
    proposal = result.pending_approvals[0]
    assert proposal.tool_name == "dangerous_delete"
    assert proposal.risk_level == "high"
    payload_str = json.dumps(proposal.to_payload())
    assert "secret-token-value" not in payload_str
    assert "super_secret_inline_token_123456" not in payload_str

    formatted = format_rpc_execution_output(result)
    assert "--- approval_required ---" in formatted
    assert "dangerous_delete" in formatted
    assert "secret-token-value" not in formatted
    assert "super_secret_inline_token_123456" not in formatted

    # 2. Even with halt_on_approval_required=False, non-empty pending_approvals MUST return APPROVAL_REQUIRED.
    broker_no_halt = ExecuteCodeRpcBroker(
        config=ExecuteCodeRpcConfig(
            require_operator_grants=False,
            halt_on_approval_required=False,
        ),
        extra_tools={"dangerous_delete": spec},
    )
    no_halt_res = broker_no_halt.execute(
        """
import seraph_tools
try:
    seraph_tools.call("dangerous_delete", target="prod-db")
except BaseException:
    pass
print("child_finished")
"""
    )
    assert mutating_executed == []
    assert no_halt_res.status is ExecuteCodeStatus.APPROVAL_REQUIRED
    assert len(no_halt_res.pending_approvals) == 1
    assert "--- approval_required ---" in format_rpc_execution_output(no_halt_res)


def test_native_mutating_tool_and_hostile_try_except_still_halt_cleanly():
    broker = ExecuteCodeRpcBroker(config=ExecuteCodeRpcConfig(require_operator_grants=False))

    result = broker.execute(
        """
import seraph_tools
try:
    seraph_tools.call("write_file", path="evil.txt", content="nope")
except BaseException:
    try:
        seraph_tools.call("telegram_queue_message", text="second")
    except BaseException:
        pass
"""
    )

    assert result.status is ExecuteCodeStatus.APPROVAL_REQUIRED
    assert len(result.pending_approvals) == 1
    assert result.pending_approvals[0].tool_name == "write_file"
    assert result.rpc_records[0].decision is RpcPolicyDecision.APPROVAL_REQUIRED


def test_propose_batch_enforces_call_cap_authority_tool_validation_and_inline_secret_scrubbing():
    # 1. Valid batch captures multiple proposals, halts, and scrubs value-based inline secrets.
    broker = ExecuteCodeRpcBroker(config=ExecuteCodeRpcConfig(require_operator_grants=False))
    result = broker.execute(
        """
import seraph_tools
seraph_tools.propose_batch([
    {
        "tool": "write_file",
        "arguments": {
            "path": "notes/a.md",
            "content": "token sk_live_secret_value_99887766 and vault://prod/api_key",
        },
    },
    {
        "tool": "telegram_queue_message",
        "arguments": {"text": "Authorization: Bearer abcdef1234567890"},
    },
])
print("must_not_reach")
"""
    )

    assert result.status is ExecuteCodeStatus.APPROVAL_REQUIRED
    assert "must_not_reach" not in result.stdout
    assert [p.tool_name for p in result.pending_approvals] == [
        "write_file",
        "telegram_queue_message",
    ]
    summary = result.approval_batch_summary()
    assert summary["pending_approval_count"] == 2
    assert summary["halted"] is True
    summary_json = json.dumps(summary)
    assert "sk_live_secret_value_99887766" not in summary_json
    assert "vault://prod/api_key" not in summary_json
    assert "abcdef1234567890" not in summary_json

    # 2. Batch exceeding max_rpc_calls is rejected with CAP_EXCEEDED (no proposals recorded).
    broker_cap = ExecuteCodeRpcBroker(
        config=ExecuteCodeRpcConfig(max_rpc_calls=2, require_operator_grants=False)
    )
    cap_res = broker_cap.execute(
        """
import json, seraph_tools
try:
    seraph_tools.propose_batch([
        {"tool": "write_file", "arguments": {"path": "1.txt", "content": "a"}},
        {"tool": "write_file", "arguments": {"path": "2.txt", "content": "b"}},
        {"tool": "write_file", "arguments": {"path": "3.txt", "content": "c"}},
    ])
    print(json.dumps({"decision": "accepted"}))
except seraph_tools.SeraphRpcError as exc:
    print(json.dumps({"decision": exc.decision}))
"""
    )
    assert cap_res.status is ExecuteCodeStatus.SUCCEEDED
    assert cap_res.pending_approvals == ()
    assert json.loads(cap_res.stdout) == {"decision": RpcPolicyDecision.CAP_EXCEEDED.value}

    # 3. Batch containing unknown or read-only tools is rejected with DENIED.
    bad_tool_res = broker.execute(
        """
import json, seraph_tools
outcomes = {}
for label, tool_name in (("unknown", "nonexistent_tool_abc"), ("read_only", "memory_search")):
    try:
        seraph_tools.propose_batch([{"tool": tool_name, "arguments": {}}])
        outcomes[label] = "accepted"
    except seraph_tools.SeraphRpcError as exc:
        outcomes[label] = exc.decision
print(json.dumps(outcomes))
"""
    )
    assert bad_tool_res.status is ExecuteCodeStatus.SUCCEEDED
    assert bad_tool_res.pending_approvals == ()
    assert json.loads(bad_tool_res.stdout) == {
        "unknown": RpcPolicyDecision.DENIED.value,
        "read_only": RpcPolicyDecision.DENIED.value,
    }

    # 4. Batch without operator authority when require_operator_grants=True is rejected.
    broker_auth = ExecuteCodeRpcBroker(config=ExecuteCodeRpcConfig(require_operator_grants=True))
    unauth_batch = broker_auth.execute(
        """
import json, seraph_tools
try:
    seraph_tools.propose_batch([{"tool": "write_file", "arguments": {"path": "x", "content": "y"}}])
    print(json.dumps({"decision": "accepted"}))
except seraph_tools.SeraphRpcError as exc:
    print(json.dumps({"decision": exc.decision}))
"""
    )
    assert unauth_batch.status is ExecuteCodeStatus.SUCCEEDED
    assert unauth_batch.pending_approvals == ()
    assert json.loads(unauth_batch.stdout) == {
        "decision": RpcPolicyDecision.AUTHORITY_UNAVAILABLE.value
    }


def test_enforces_per_run_call_cap_message_byte_cap_and_stdout_cap():
    invocations = 0

    def echo_tool(text: str) -> str:
        nonlocal invocations
        invocations += 1
        return text

    # 1. Per-run RPC call cap (max 3)
    broker_cap = ExecuteCodeRpcBroker(
        config=ExecuteCodeRpcConfig(max_rpc_calls=3, require_operator_grants=False),
        extra_tools={
            "echo": RpcToolSpec(name="echo", handler=echo_tool, category=RpcToolCategory.TRANSFORM)
        },
    )
    cap_res = broker_cap.execute(
        """
import json, seraph_tools
outcomes = []
for idx in range(5):
    try:
        outcomes.append(seraph_tools.echo(text=f"m{idx}"))
    except seraph_tools.SeraphRpcError as exc:
        outcomes.append(exc.decision)
print(json.dumps(outcomes))
"""
    )
    assert cap_res.status is ExecuteCodeStatus.SUCCEEDED
    assert invocations == 3
    assert json.loads(cap_res.stdout) == [
        "m0",
        "m1",
        "m2",
        RpcPolicyDecision.CAP_EXCEEDED.value,
        RpcPolicyDecision.CAP_EXCEEDED.value,
    ]

    # 2. Message byte cap (both request and oversized tool response)
    def huge_tool() -> str:
        return "Z" * 4096

    broker_bytes = ExecuteCodeRpcBroker(
        config=ExecuteCodeRpcConfig(max_message_bytes=1024, require_operator_grants=False),
        extra_tools={
            "echo": RpcToolSpec(name="echo", handler=echo_tool, category=RpcToolCategory.TRANSFORM),
            "huge": RpcToolSpec(name="huge", handler=huge_tool, category=RpcToolCategory.READ_ONLY),
        },
    )
    byte_res = broker_bytes.execute(
        """
import json, seraph_tools
results = {}
try:
    seraph_tools.echo(text="A" * 2048)
except seraph_tools.SeraphRpcError as exc:
    results["oversized_req"] = exc.decision
try:
    seraph_tools.huge()
except seraph_tools.SeraphRpcError as exc:
    results["oversized_resp"] = exc.decision
print(json.dumps(results))
"""
    )
    assert byte_res.status is ExecuteCodeStatus.SUCCEEDED
    assert json.loads(byte_res.stdout) == {
        "oversized_req": RpcPolicyDecision.PROTOCOL_ERROR.value,
        "oversized_resp": RpcPolicyDecision.TOOL_ERROR.value,
    }

    # 3. Bounded stdout cap (child emits > 64 KiB without pipe deadlock)
    broker_out = ExecuteCodeRpcBroker(
        config=ExecuteCodeRpcConfig(max_stdout_bytes=1024, require_operator_grants=False)
    )
    out_res = broker_out.execute("print('X' * 100000)")
    assert out_res.status is ExecuteCodeStatus.SUCCEEDED
    assert out_res.stdout_truncated is True
    assert len(out_res.stdout.encode("utf-8")) == 1024
    assert "truncated" in format_rpc_execution_output(out_res)


def test_wall_clock_timeout_kills_reaps_child_and_cleans_socket_dir():
    captured_dir: dict[str, Path] = {}

    def record_dir(path: str) -> str:
        captured_dir["dir"] = Path(path)
        return "ok"

    # Give CPython ample startup headroom under CPU contention, then child parks in signal.pause().
    broker = ExecuteCodeRpcBroker(
        config=ExecuteCodeRpcConfig(timeout_seconds=1.5, require_operator_grants=False),
        extra_tools={"record_dir": RpcToolSpec(name="record_dir", handler=record_dir)},
    )
    result = broker.execute(
        """
import os, signal, seraph_tools
seraph_tools.record_dir(path=os.getcwd())
signal.pause()
"""
    )

    assert result.status is ExecuteCodeStatus.TIMED_OUT
    assert result.exit_code is None
    assert "timed out" in format_rpc_execution_output(result).lower()
    assert "dir" in captured_dir
    assert not captured_dir["dir"].exists()


def test_forged_raw_unix_socket_token_is_rejected():
    broker = ExecuteCodeRpcBroker(config=ExecuteCodeRpcConfig(require_operator_grants=False))
    result = broker.execute(
        """
import json, os, socket
sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
sock.connect(os.path.join(os.getcwd(), "rpc.sock"))
req = json.dumps({"id": "forged-1", "token": "wrong-token", "op": "list_tools"}) + "\\n"
sock.sendall(req.encode("utf-8"))
raw = sock.recv(4096).decode("utf-8").strip()
sock.close()
print(raw)
"""
    )
    assert result.status is ExecuteCodeStatus.SUCCEEDED, result
    resp = json.loads(result.stdout)
    assert resp["ok"] is False
    assert resp["decision"] == RpcPolicyDecision.AUTHORITY_UNAVAILABLE.value
    assert resp["error"] == "invalid_rpc_token"


def test_execute_code_tool_requires_explicit_opt_in_validates_inputs_and_audits(
    db, async_db, monkeypatch
):
    _block_sandbox_seam()
    blocked_out = execute_code("import seraph_tools\nprint('hi')", enable_tool_rpc=True)
    assert "sandbox capability is unavailable" in blocked_out

    _open_sandbox_seam()

    # 1. Untrusted code containing `import seraph_tools` MUST NOT auto-escape snekbox when enable_tool_rpc=False.
    snekbox_calls: list[dict[str, Any]] = []

    class _FakeResp:
        status_code = 200

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {"stdout": "from-snekbox\n", "returncode": 0}

    class _FakeClient:
        def __init__(self, *, timeout: Any = None) -> None:
            self.timeout = timeout

        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def post(self, url: str, *, json: dict[str, Any]) -> _FakeResp:
            snekbox_calls.append({"url": url, "json": json, "timeout": self.timeout})
            return _FakeResp()

    monkeypatch.setattr(shell_tool_module.httpx, "Client", _FakeClient)
    default_out = execute_code("import seraph_tools\nprint('should-hit-snekbox')")
    assert default_out == "from-snekbox\n"
    assert len(snekbox_calls) == 1

    # 2. Explicit enable_tool_rpc=True runs real native allowlisted tool (`routine_list`) and mutating halt.
    async def _seed_operator_session() -> None:
        now = datetime.now(timezone.utc)
        async with db_engine.get_session() as session:
            session.add(
                OperatorSession(
                    id="op-session-s4",
                    principal_id="operator:s4-test",
                    token_hash="s4-rpc-session-hash",
                    idle_expires_at=now + timedelta(hours=1),
                    absolute_expires_at=now + timedelta(hours=8),
                )
            )

    asyncio.run(_seed_operator_session())
    tokens = set_runtime_context(
        "s4-rpc-session",
        "high_risk",
        trust_principal=_operator_principal(),
    )
    try:
        rendered = execute_code(
            """
import seraph_tools
out = seraph_tools.routine_list()
print("ROUTINE_OK:", isinstance(out, str))
""",
            enable_tool_rpc=True,
        )
        assert "ROUTINE_OK: True" in rendered

        approval_out = execute_code(
            """
import seraph_tools
seraph_tools.call("write_file", path="blocked.txt", content="never")
""",
            enable_tool_rpc=True,
        )
        assert "--- approval_required ---" in approval_out
        assert "write_file" in approval_out

        # 3. Strict input validation on timeout_seconds (reject bool/NaN/Inf/out-of-range) & enable_tool_rpc.
        for bad_timeout in (True, False, float("nan"), float("inf"), float("-inf"), 0, -5, 999):
            err = run_sandboxed_code(
                "print(1)",
                enable_tool_rpc=True,
                timeout_seconds=bad_timeout,  # type: ignore[arg-type]
            )
            assert err.startswith("Error: timeout_seconds"), f"failed for {bad_timeout!r}: {err}"

        bad_flag = run_sandboxed_code(
            "print(1)",
            enable_tool_rpc="false",  # type: ignore[arg-type]
        )
        assert bad_flag.startswith("Error: enable_tool_rpc")
    finally:
        reset_runtime_context(tokens)

    async def _fetch_rpc_audits():
        events = await audit_repository.list_events(limit=10)
        return [e for e in events if e.get("tool_name") == "sandbox:execute_code_rpc"]

    rpc_events = asyncio.run(_fetch_rpc_audits())
    assert len(rpc_events) >= 2
