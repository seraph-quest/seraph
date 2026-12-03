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
    assert set(popen) == {"_spawn_sandboxed", "run_owned_argv"}
    assert len(popen["run_owned_argv"]) == 1
    run_owned = next(node for node in ast.walk(tree)
                     if isinstance(node, ast.FunctionDef) and node.name == "run_owned_argv")
    branch = next(node for node in ast.walk(run_owned)
                  if isinstance(node, ast.If) and ast.unparse(node.test) == "sandbox is None")
    assert popen["run_owned_argv"][0] in list(ast.walk(branch.body[0]))
    # Every sandboxed spawn passes the view's fds and a new session.
    spawned = _calls(tree, "_spawn_sandboxed")
    assert set(spawned) == {"run_owned_argv", "ProcessRuntimeManager.start_process"}
    for calls in spawned.values():
        for call in calls:
            keywords = {keyword.arg: ast.unparse(keyword.value) for keyword in call.keywords}
            assert keywords.get("start_new_session") == "True"
            assert keywords.get("pass_fds") in {"sandbox.pass_fds", "sandbox.launch.pass_fds"}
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
