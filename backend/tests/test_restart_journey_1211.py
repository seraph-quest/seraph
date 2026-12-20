"""#1211 acceptance: the goal journey through the real managed entry survives a whole-tree restart.

The real ``managed_entry.py`` starts the Node supervisor, the worker and the plugin tree. Mid-journey the tree is
killed: the worker stops in order and the supervisor ends, as a launcher (``manage.sh``, systemd, Compose) sees it.
A new managed backend on the same workspace then carries on.

Two parts:

- Everywhere the reviewed Cordis package is built: boot retires the legacy owner after a verified backup, the R1
  domains are Cordis-owned on this boot's proof, and the goal, the owner epochs and the single retirement survive
  the restart unchanged.
- Only where the pinned native profile ``json-python-bwrap-v1`` is supplied (``SERAPH_TEST_TOOL_PACKAGE_RUNTIME``,
  like the other authored-package tests): goal -> typed task -> ``local_authored_json`` -> artifact -> readback ->
  ``no_learning`` across the restart, and a revoked grant rejected at dispatch and readback. Elsewhere it is
  skipped, never claimed.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import signal

import httpx
import pytest

from src.runtime_plugins.cutover import R1_DOMAINS
from tests.support import managed_entry_1210 as support
from tests.support.processes import spawned  # noqa: F401 - fixture
from tests.support.sync import wait_until_blocking

needs_runtime = pytest.mark.skipif(not support.AVAILABLE, reason="the reviewed Cordis package is not built here")
needs_native = pytest.mark.skipif("SERAPH_TEST_TOOL_PACKAGE_RUNTIME" not in os.environ,
                                  reason="optional locally prepared tool package runtime not supplied")
INFERENCE = "seraph.inference.v1"


def _client(backend) -> httpx.Client:
    origin = f"http://127.0.0.1:{backend.port}"
    return httpx.Client(base_url=origin, headers={"origin": origin}, trust_env=False, timeout=60)


def _status(client: httpx.Client) -> dict:
    response = client.get("/api/runtime/status")
    assert response.status_code == 200, response.text
    return response.json()


def _owners(status: dict) -> dict:
    return {row["domain"]: (row["owner_kind"], row["epoch"], row["state"]) for row in status["runtime_domains"]}


FACADES = ("goals", "memory", "artifacts")


def _facades(status: dict) -> dict:
    """Each facade provider's state and facade activation, as the worker reports them."""
    return {item["provider"]: (item["state"], item.get("facade")) for item in status["providers"]["providers"]
            if item["provider"] in FACADES}


def _kill_the_tree(backend) -> dict:
    """SIGKILL the plugin tree; the worker stops in order and the supervisor ends with why the tree ended."""
    worker, tree = support.managed_children(backend.process.pid)
    os.kill(tree, signal.SIGKILL)
    code = backend.wait_exit()
    record = backend.exit_record("seraph_worker_exit")
    assert code != 0 and record["workspace_lock"] == "released", backend.text()[-4000:]
    assert support.group_members(worker) == []
    return record


def _backups(base: Path) -> list[Path]:
    return sorted(path for path in base.rglob("*.zip") if "backup" in str(path.relative_to(base)))


@needs_runtime
def test_the_retired_composition_and_the_goal_survive_a_whole_tree_restart(tmp_path, spawned):  # noqa: F811
    base = tmp_path.resolve()
    backend = support.start(spawned, base)
    backend.wait_ready()
    with _client(backend) as client:
        status = _status(client)
        retirement = status["legacy_retirement"]
        # The managed worker holds the owner lease, so boot retires the legacy owner after a verified backup.
        if retirement["state"] != "retired":
            log = backend.text()
            cause = log.find("State maintenance backup")
            pytest.fail(f"{retirement}\n" + (log[cause:cause + 6000] if cause >= 0 else log[-4000:]), pytrace=False)
        backup = Path(retirement["backup_path"])
        assert backup.is_file() and _backups(base) == [backup]
        owners = _owners(status)
        # R1: each remaining transferable domain moved on this boot's proof; inference stays pinned to Python.
        assert all(owners[domain][0::2] == ("cordis", "ready") for domain in R1_DOMAINS), owners
        assert owners[INFERENCE] == ("legacy", 1, "ready")
        assert status["chat_runtime"]["loop"] == "cordis.agent-loop.v1"
        # The boot cutover moved the facade domains after the host first asked their facades; they were asked
        # again, so each provider serves under its Cordis owner in this same boot.
        assert _facades(status) == {name: ("active", "activated") for name in FACADES}, status["providers"]
        created = client.post("/api/goals", json={"title": "Survives a whole-tree restart"})
        assert created.status_code == 200, created.text
        goal = created.json()
        refused = client.post("/api/runtime/composition/domains/seraph.goals.v1/owner", json={
            "target": "legacy", "expected_epoch": owners["seraph.goals.v1"][1], "confirm_domain": "seraph.goals.v1"})
        assert refused.status_code == 409 and refused.json()["detail"]["code"] == "composition_legacy_retired"

    # Mid-journey, the whole tree goes.
    record = _kill_the_tree(backend)
    assert record["exit"] == "plugin_tree_lost", record

    again = support.start(spawned, base, name="restarted")
    again.wait_ready()
    with _client(again) as client:
        status = _status(client)
        # Still retired, from the same backup: no second backup and no second marker.
        assert status["legacy_retirement"] == retirement and _backups(base) == [backup]
        # No owner moved: the restart is not a second cutover, so nothing bound to an epoch is invalidated.
        assert _owners(status) == owners
        assert _facades(status) == {name: ("active", "activated") for name in FACADES}, status["providers"]
        listed = client.get("/api/goals")
        assert listed.status_code == 200, listed.text
        kept = [item for item in listed.json() if item["id"] == goal["id"]]
        assert len(kept) == 1 and kept[0]["title"] == "Survives a whole-tree restart"
    again.process.send_signal(signal.SIGTERM)
    assert again.wait_exit() == 0, again.text()[-4000:]


# ------------------------------------------------------------------ the native step (pinned profile only)

def _install_runtime(workspace: Path) -> None:
    """Place the supplied pinned profile where the backend reads it, as an operator prepares it."""
    bundle = Path(os.environ["SERAPH_TEST_TOOL_PACKAGE_RUNTIME"])
    assert bundle.is_dir(), f"supplied optional tool package runtime unavailable: {bundle}"
    target = workspace / "artifacts/tool-package-runtime/json-python-bwrap-v1"
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    shutil.copytree(bundle, target)
    for name in ("bwrap", "rootfs/runtime/bin/isolated-python", "rootfs/lib64/ld-linux-x86-64.so.2"):
        os.chmod(target / name, 0o700)
    (target / "rootfs/proc").mkdir(mode=0o700, exist_ok=True)


def _ok(response: httpx.Response) -> dict:
    assert response.status_code == 200, response.text
    return response.json()


def _review_and_activate(client: httpx.Client, packet: dict, goal_id: str, package_root: Path) -> None:
    pack_id = packet["pack_id"]
    reviewed = _ok(client.post(f"/api/capability-packs/{pack_id}/review", json={
        "goal_id": goal_id, "goal_revision": 1, "root_path": str(package_root), "content_digest": packet["content_digest"],
        "authority_digest": packet["authority_digest"], "acknowledge_unsigned_local": True}))
    approval = _ok(client.post(f"/api/capability-packs/{pack_id}/approvals", json={
        "action": "activate", "goal_id": goal_id, "digest": packet["content_digest"], "version": "1.0.0",
        "content_digest": packet["content_digest"], "authority_digest": packet["authority_digest"]}))
    approval_id = approval["approval"]["approval_id"]
    _ok(client.post(f"/api/capability-packs/{pack_id}/approvals/{approval_id}/approve", json={}))
    _ok(client.post(f"/api/capability-packs/{pack_id}/activate", json={
        "manifest": packet["manifest"], "root_path": str(package_root), "goal_id": goal_id,
        "review_id": reviewed["review"]["review_id"], "approval_id": approval_id,
        "content_digest": packet["content_digest"], "authority_digest": packet["authority_digest"]}))


def _task(client: httpx.Client, task_id: str) -> dict:
    return _ok(client.get(f"/api/work-board/tasks/{task_id}"))["task"]


@needs_runtime
@needs_native
def test_the_bounded_local_journey_survives_a_whole_tree_restart_and_rejects_revoked_access(tmp_path, spawned):  # noqa: F811
    from src.extensions.authored_scaffold import scaffold_adapter
    base = tmp_path.resolve()
    workspace = base / "workspace"
    workspace.mkdir(mode=0o700)
    _install_runtime(workspace)
    # The operator's selected package lives outside the workspace: it is the operator's directory, not workspace
    # state, and the pre-retirement backup refuses a writable path the workspace does not declare.
    package_root = base / "selected-package"
    scaffold_adapter(package_root, package_id="local.time-ledger-summary", display_name="Time ledger summary")
    vector = json.loads((package_root / "evals/known-answer.json").read_bytes())

    backend = support.start(spawned, base)
    backend.wait_ready()
    with _client(backend) as client:
        assert _status(client)["legacy_retirement"]["state"] == "retired"
        goal = _ok(client.post("/api/goals", json={"title": "Summarize reviewed local time ledger", "admission_budget": {
            "reviewed_grant": True, "grant_id": "journey-1211", "max_outstanding_jobs": 1, "max_attempts": 1,
            "max_runtime_seconds": 10}}))
        packet = _ok(client.post("/api/capability-packs/authored/inspect", json={"root_path": str(package_root)}))
        assert packet["profile"]["status"] == "available", packet
        _review_and_activate(client, packet, goal["id"], package_root)
        capability = packet["descriptor"]["capability_id"]
        artifact = _ok(client.post("/api/work-board/input-artifacts", json={
            "schema_version": 1, "capability_id": capability, "goal_id": goal["id"], "goal_revision": 1,
            "input": {"schema_version": 1, "json_text": json.dumps(vector["input"]), "no_learning": True},
            "idempotency_key": "journey-1211-input"}))
        task_id = _ok(client.post("/api/work-board/tasks", json={
            "title": "Journey across a whole-tree restart", "capability_id": capability, "goal_id": goal["id"],
            "goal_revision": 1, "status": "todo", "input_artifact_id": artifact["artifact_id"],
            "idempotency_key": "journey-1211-task"}))["task"]["task_id"]

    # Mid-journey: the typed task exists; the whole tree goes before it runs or while it does.
    _kill_the_tree(backend)
    again = support.start(spawned, base, name="restarted")
    again.wait_ready()
    with _client(again) as client:
        # After the restart the task ends under the new boot: done, or, if the kill landed while it ran, an
        # Unknown outcome that is never replayed (one attempt, no output adopted).
        finished = wait_until_blocking(
            lambda: (task := _task(client, task_id))["status"] in {"done", "blocked", "unknown"} and task,
            what="the journey task to finish after the restart", state=lambda: again.text()[-2000:], bound=120.0)
        state = _ok(client.get(f"/api/work-board/tasks/{task_id}/tool-package"))
        if finished["status"] != "done":
            assert finished["status"] == "unknown" and state.get("attempt_count", 1) == 1, (finished, state)
            assert client.get(f"/api/work-board/tasks/{task_id}/tool-package-output").status_code != 200
            pytest.fail(f"the kill landed while the task ran ({finished['status']}); rerun for the done path")
        assert state["no_learning"] is True, state
        output = client.get(f"/api/work-board/tasks/{task_id}/tool-package-output")
        assert output.status_code == 200 and json.loads(output.text) == vector["output"], output.text

        # Revoked access: an input is prepared, then the exact reviewed revoke lands. A task made from it
        # afterwards is refused at creation or, if admitted, blocked by the dispatcher (never run); the first
        # task's readback is refused too. (Creating it before the revoke would race the dispatcher.)
        queued_input = _ok(client.post("/api/work-board/input-artifacts", json={
            "schema_version": 1, "capability_id": capability, "goal_id": goal["id"], "goal_revision": 1,
            "input": {"schema_version": 1, "json_text": json.dumps(vector["input"]), "no_learning": True},
            "idempotency_key": "journey-1211-queued-input"}))
        pack_id = packet["pack_id"]
        prepared = _ok(client.post(f"/api/capability-packs/{pack_id}/approvals", json={
            "action": "revoke", "goal_id": goal["id"], "digest": packet["content_digest"], "version": "1.0.0",
            "content_digest": packet["content_digest"], "authority_digest": packet["authority_digest"]}))
        revoke_id = prepared["approval"]["approval_id"]
        _ok(client.post(f"/api/capability-packs/{pack_id}/approvals/{revoke_id}/approve", json={}))
        _ok(client.post(f"/api/capability-packs/{pack_id}/revoke", json={
            "approval_id": revoke_id, "digest": packet["content_digest"], "content_digest": packet["content_digest"],
            "authority_digest": packet["authority_digest"], "reason": "#1211 journey revoke"}))
        queued = client.post("/api/work-board/tasks", json={
            "title": "Dispatched after the revoke", "capability_id": capability, "goal_id": goal["id"],
            "goal_revision": 1, "status": "todo", "input_artifact_id": queued_input["artifact_id"],
            "idempotency_key": "journey-1211-queued-task"})
        if queued.status_code == 200:
            # Admitted as a task: the dispatcher must refuse to run it under the revoked grant.
            queued_id = queued.json()["task"]["task_id"]
            refused = wait_until_blocking(
                lambda: (task := _task(client, queued_id))["status"] in {"blocked", "done", "unknown"} and task,
                what="the dispatcher to decide the task queued after the revoke", state=lambda: again.text()[-2000:],
                bound=120.0)
            assert refused["status"] == "blocked", refused
        else:
            assert queued.status_code in {403, 409}, queued.text
        assert client.get(f"/api/work-board/tasks/{task_id}/tool-package-output").status_code in {403, 409}
        second = client.post("/api/work-board/input-artifacts", json={
            "schema_version": 1, "capability_id": capability, "goal_id": goal["id"], "goal_revision": 1,
            "input": {"schema_version": 1, "json_text": json.dumps(vector["input"]), "no_learning": True},
            "idempotency_key": "journey-1211-after-revoke"})
        assert second.status_code in {403, 409}, second.text
    again.process.send_signal(signal.SIGTERM)
    assert again.wait_exit() == 0, again.text()[-4000:]
