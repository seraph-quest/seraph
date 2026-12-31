"""Agent commands reach the OS only through the process sandbox (#1103).

Every subprocess shape under ``backend/src`` is already inventoried by
``runtime_plugins/inventory.py`` (``tests/test_source_inventory_1205.py``
fails on a new one), so this file checks only what that scan cannot: inside
``process_tools`` every agent launch goes through the sandbox, and the other
bwrap launchers bind no runtime-owned workspace state writable.
"""
from __future__ import annotations

import ast
from pathlib import Path
import sys

from src.execution.repo_isolation import (
    CommandIsolation,
    IsolationLimits,
    IsolationPosture,
    IsolationRuntime,
)
from src.workspace import AgentAccessIndex, AgentWorkspaceAccess

SOURCE = Path(__file__).resolve().parents[1] / "src"


def _calls(tree: ast.AST, name: str) -> dict[str, list[ast.Call]]:
    """Calls of ``name`` (a bare name or an attribute) keyed by their enclosing function path."""
    found: dict[str, list[ast.Call]] = {}

    def visit(node: ast.AST, scope: tuple[str, ...]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                visit(child, (*scope, child.name))
                continue
            if isinstance(child, ast.Call):
                function = child.func
                called = function.id if isinstance(function, ast.Name) else (
                    ast.unparse(function) if isinstance(function, ast.Attribute) else "")
                if called == name:
                    found.setdefault(".".join(scope), []).append(child)
            visit(child, scope)

    visit(tree, ())
    return found


def test_process_tools_launch_agent_commands_only_through_the_sandbox():
    tree = ast.parse((SOURCE / "tools" / "process_tools.py").read_text(encoding="utf-8"))
    # Two Popen sites: the sandbox launcher, and run_owned_argv's unsandboxed
    # branch, which only the GitHub CLI reader reaches (#1335; the seam test
    # pins run_owned_argv's callers to run_command and that reader).
    popen = _calls(tree, "subprocess.Popen")
    # macOS (#1129) forks the Seatbelt leader in ``_fork_seatbelt``, the same launcher job.
    # Offline bwrap (--unshare-net) launches fork in ``_fork_offline``, also only from ``_spawn_sandboxed``.
    assert set(popen) == {"_fork_into_network", "_fork_offline", "_fork_seatbelt", "run_owned_argv"}
    assert len(popen["run_owned_argv"]) == 1
    run_owned = next(node for node in ast.walk(tree)
                     if isinstance(node, ast.FunctionDef) and node.name == "run_owned_argv")
    branch = next(node for node in ast.walk(run_owned)
                  if isinstance(node, ast.If) and ast.unparse(node.test) == "sandbox is None")
    assert popen["run_owned_argv"][0] in list(ast.walk(branch.body[0]))
    # Every sandboxed spawn passes the view's fds, its agent network (#1130) and a new session.
    spawned = _calls(tree, "_spawn_sandboxed")
    assert set(spawned) == {"run_owned_argv", "ProcessRuntimeManager.start_process"}
    for calls in spawned.values():
        for call in calls:
            keywords = {keyword.arg: ast.unparse(keyword.value) for keyword in call.keywords}
            assert keywords.get("start_new_session") == "True"
            assert keywords.get("pass_fds") in {"sandbox.pass_fds", "sandbox.launch.pass_fds"}
            assert keywords.get("network") in {"sandbox.network", "sandbox.launch.network"}
            assert keywords.get("network_mode") in {None, "getattr(sandbox, 'network_mode', 'joined')"}
    # The fork itself runs only as the launcher job of ``_spawn_sandboxed``, with the
    # bootstrap's --join-netns argv and the network's held fds: there is no host-network launch.
    assert set(_calls(tree, "_fork_into_network")) == {"_spawn_sandboxed"}
    assert set(_calls(tree, "_fork_offline")) == {"_spawn_sandboxed"}
    assert set(_calls(tree, "_fork_seatbelt")) == {"_spawn_sandboxed"}
    fork = popen["_fork_into_network"][0]
    assert ast.unparse(fork.args[0]) == "joined"
    assert {keyword.arg: ast.unparse(keyword.value) for keyword in fork.keywords}["pass_fds"] == (
        "[*pass_fds, *network.join_fds()]")
    fork_offline = popen["_fork_offline"][0]
    assert ast.unparse(fork_offline.args[0]) == "argv"
    assert {keyword.arg: ast.unparse(keyword.value) for keyword in fork_offline.keywords}["pass_fds"] == "pass_fds"
    assert ast.unparse(spawned["ProcessRuntimeManager.start_process"][0].args[0]) == "sandbox.launch.argv"
    # run_command hands run_owned_argv the prepared sandbox, never a bare argv.
    owned = _calls(tree, "run_owned_argv")
    assert set(owned) == {"ProcessRuntimeManager.run_command"}
    keywords = {keyword.arg: ast.unparse(keyword.value) for keyword in owned["ProcessRuntimeManager.run_command"][0].keywords}
    assert keywords["sandbox"] == "sandbox.launch"
    assert ast.unparse(owned["ProcessRuntimeManager.run_command"][0].args[0]) == "sandbox.launch.argv"


def _binds(argv: list[str]) -> list[tuple[str, str]]:
    pairs = []
    for index, item in enumerate(argv):
        if item in {"--bind", "--ro-bind", "--bind-try", "--ro-bind-try", "--dev-bind"}:
            pairs.append((item, argv[index + 1]))
    return pairs


def test_tool_package_supervisor_binds_no_runtime_owned_state_writable(tmp_path):
    tree = ast.parse((SOURCE / "execution" / "tool_package_supervisor.py").read_text(encoding="utf-8"))
    argv = next(node for node in ast.walk(tree) if isinstance(node, ast.List)
                and any(isinstance(item, ast.Constant) and item.value == "--unshare-all" for item in node.elts))
    items = [ast.unparse(item) if not isinstance(item, ast.Constant) else item.value for item in argv.elts]
    binds = _binds(items)
    assert ("--bind", "str(output / 'result.json')") in binds
    writable = [source for flag, source in binds if flag == "--bind"]
    assert writable == ["str(output / 'result.json')"], "only the precreated result file may be writable"
    assert {source for flag, source in binds if flag == "--ro-bind"} == {
        "str(runtime_root / 'rootfs')", "str(stage / 'input.json')", "str(stage / 'package.py')"}
    # The concrete roots: the reviewed runtime is READ_ONLY registry state
    # (bound read-only) and the stage is ordinary artifact space.
    index = AgentAccessIndex(tmp_path)
    runtime = tmp_path / "artifacts" / "tool-package-runtime" / "profile" / "rootfs"
    stage = tmp_path / "artifacts" / "tool-package-runs" / "job-1"
    assert index.access(runtime) is AgentWorkspaceAccess.READ_ONLY
    assert index.access(stage / "out" / "result.json") is AgentWorkspaceAccess.READ_WRITE


def test_repo_sandbox_binds_no_runtime_owned_workspace_state(tmp_path):
    workspace = tmp_path.resolve()
    stage = workspace / "artifacts" / "repo-sandbox" / "staging" / "token"
    for path in (stage / "repo", stage / "home", stage / "tmp"):
        path.mkdir(parents=True)
    limits = IsolationLimits()
    posture = IsolationPosture("isolated", "bwrap_userns", "netns_loopback_only_verified",
                               "rlimit_cpu_as_fsize_nproc_and_wall_timeout", "snapshot_bind_only",
                               bwrap_path="/usr/bin/bwrap", prlimit_path="/usr/bin/prlimit",
                               limits_digest=limits.digest)
    isolation = CommandIsolation(posture, IsolationRuntime(Path(sys.executable)), limits, stage,
                                 (stage / "home", stage / "tmp"))
    argv, _env = isolation.command(["git", "status"], stage / "repo", {})
    index = AgentAccessIndex(workspace)
    for flag, source in _binds(argv):
        path = Path(source)
        if workspace not in path.parents and path != workspace:
            continue
        access = index.access(path)
        assert access is not AgentWorkspaceAccess.DENIED, source
        if flag == "--bind":
            assert access is AgentWorkspaceAccess.READ_WRITE, source


# Every subprocess row the sandbox seam owns, each reviewed (#1399 review #6). A
# new spawn under ``seraph.sandbox.v1`` fails here until it is sandboxed or listed.
_REVIEWED_SANDBOX_SPAWNS = {
    # Agent commands: always the OS sandbox (#1103).
    "src.tools.process_tools:_fork_into_network": "the one agent-command fork, on the launcher thread, "
                                                  "joined to its agent network (#1130)",
    "src.tools.process_tools:_fork_offline": "offline bwrap (--unshare-net) agent-command fork, "
                                             "called only from _spawn_sandboxed (#1130/#1694)",
    "src.tools.process_tools:run_owned_argv": "sandboxed for run_command; unsandboxed only for the "
                                              "reviewed GitHub CLI reader (#1335), pinned in test_sandbox_seam_1329",
    "src.tools.execute_code_rpc:ExecuteCodeRpcBroker.execute": "OS-sandboxed (sandbox-exec/bwrap) execute_code v2 "
                                                               "child with empty env and Unix RPC socket (#1684); "
                                                               "relies on caller-enforced require_sandbox() via "
                                                               "shell_tool.py:102 (_require_sandbox_unless_admitted)",
    "src.tools.process_limit_bootstrap:main": "the bootstrap's exec of bwrap inside an agent-command launch",
    "src.tools.process_tools:_fork_seatbelt": "the macOS agent-command fork (#1129), on the launcher thread: "
                                              "bootstrap -> Seatbelt supervisor -> sandbox-exec",
    "src.execution.seatbelt_supervisor:main": "starts sandbox-exec with the launch's profile (#1129)",
    "src.execution.process_isolation:run_under_macos_seatbelt_rss_watchdog": (
        "darwin-only pinned non-symlink /usr/bin/sandbox-exec document/helper subprocess with strict "
        "S-expression profile allowlist and RSS/wall-clock watchdog (#1319/#1818/#1825); fails closed"
    ),
    "src.execution.process_seatbelt:_probe_launch": "the fixed macOS probe program in a synthetic view (#1129)",
    # Sandbox self-tests: fixed programs, no agent input.
    "src.execution.process_isolation:bwrap_flags": "bwrap --help, fixed argv",
    "src.execution.process_isolation:_run_probe_launch": "the fixed probe program in a synthetic view",
    "src.execution.process_isolation:AgentNetwork._create_anchor": "the agent network anchor (#1130): bwrap with "
                                                                   "a fixed pause program, no workspace, no agent input",
    "src.execution.process_isolation:AgentNetwork.attach_pasta": "pasta attached to the anchor (#1130 slice 2): "
                                                                 "fixed flags, no agent input; only the operator "
                                                                 "allow-list's loopback ports (slice 3)",
    "src.execution.process_isolation:AgentNetwork._setup": "the network setup helper (#1130 slice 2): ip -batch "
                                                           "with Seraph's blocked routes, only CAP_NET_ADMIN",
    # Reviewed tool packages: their own bwrap rootfs (checked below).
    "src.execution.tool_package_runner:execute": "starts the reviewed tool-package supervisor",
    "src.execution.tool_package_supervisor:run_isolated": "the tool-package bwrap launch",
}


def test_every_sandbox_seam_subprocess_is_sandboxed_or_reviewed():
    from src.runtime_plugins import inventory

    spawns = {row.key for row in inventory.OWNERS
              if row.domain == "seraph.sandbox.v1" and "subprocess" in row.shapes}
    assert spawns == set(_REVIEWED_SANDBOX_SPAWNS), (
        "a seraph.sandbox.v1 subprocess row is neither the sandbox launcher nor reviewed: "
        f"{sorted(spawns ^ set(_REVIEWED_SANDBOX_SPAWNS))}")
