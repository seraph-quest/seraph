"""Physical protocol negatives and genuine Source-registered bundle staging."""
from __future__ import annotations

import json
import base64
import fcntl
import select
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time

import pytest

from src.execution import repo_original_producer as producer
from src.execution import repo_supervisor
from tests.test_general_task_planner import accounting_db, forbid_external_inference
from tests.repository_admission_lifecycle import repository_admission_signer
from tests.support.processes import spawned  # noqa: F401  (fixture)


def test_original_producer_requires_committed_registration_before_any_command(tmp_path):
    from datetime import datetime, timezone, timedelta
    directory = tmp_path / "durable"
    directory.mkdir(mode=0o700)
    guard = os.open(tmp_path / "guard", os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
    parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    request = directory / "admission.json"
    wall_cutoff = (datetime.now(timezone.utc) + timedelta(seconds=5)).isoformat()
    request.write_bytes(producer.canonical({"deadline_at": time.monotonic() + 5,
        "original_producer": {"schema": producer.PROFILE_V2,
            "original_deadline_at": wall_cutoff, "durability_filename": producer.DURABILITY_FILE,
            "dispatch_marker": producer.DISPATCH_FILE, "directory": str(directory), "nonce": producer.secrets.token_hex(32),
            "sources": producer.original_producer_sources(),
            "job": {"execution_deadline_at": wall_cutoff}}}))
    request.chmod(0o600)
    process = subprocess.Popen([sys.executable, "-I", "-B", producer.__file__, str(request),
        str(child.fileno()), str(guard)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, pass_fds=(child.fileno(), guard), start_new_session=True)
    child.close()
    try:
        try:
            ready = producer.receive(parent, time.monotonic() + 5)
        except ValueError as exc:
            if str(exc) != "original_producer_parent_eof":
                raise
            stdout, stderr = process.communicate(timeout=5)
            pytest.fail("original producer EOF before READY; exit=" + str(process.returncode)
                + "; stderr=" + stderr[:4096].decode(errors="replace")
                + "; stdout_bytes=" + str(len(stdout)))
        assert ready["kind"] == "ready" and ready["pid"] == process.pid
        assert ready["admission_digest"] == producer.digest(request.read_bytes())
        assert ready["start_identity"] == repo_supervisor.start_identity(process.pid)
        pidfd = repo_supervisor.pidfd_open(process.pid)
        poll = select.poll()
        poll.register(pidfd, select.POLLIN)
        assert not poll.poll(0)
        os.close(guard)
        guard = None
        contender = os.open(tmp_path / "guard", os.O_RDWR | os.O_NOFOLLOW)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(contender)
        # Closing before ACK exercises the real producer's conservative prefix.
        parent.close()
        stdout, stderr = process.communicate(timeout=5)
        assert process.returncode != 0
        assert poll.poll(0)
        os.close(pidfd)
        contender = os.open(tmp_path / "guard", os.O_RDWR | os.O_NOFOLLOW)
        try:
            fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(contender)
        assert b"original_producer_parent_eof" in stderr
        assert not stdout
        # No ACK, so no dispatch marker: provably no command could start (#1063).
        assert sorted(path.name for path in directory.iterdir()) == ["admission.json"]
        assert not (directory / producer.DISPATCH_FILE).exists()
        assert not producer.dispatch_marker_present(directory)
        assert not (directory / "completion.json").exists()
        # An attacker cannot adopt this actual producer's public ready record
        # into a self-issued completion after the real signing process dies.
        projection = {key: value for key, value in ready.items() if key != "kind"}
        for name in ("directory_identity", "guard_identity"):
            projection[name] = tuple(projection[name])
        observed = producer.OriginalProducerReady(**projection)
        deadline = json.loads(request.read_bytes())["deadline_at"]
        forged = {"schema": producer.COMPLETION, "ready": observed.projection(),
            "registration_digest": "a" * 64, "admission_digest": observed.admission_digest,
            "outcome": "completed_requested_checks", "manifest": {}, "outputs": {},
            "finished_monotonic": deadline - 1, "deadline_monotonic": deadline,
            "finished_wall": "2026-01-01T00:00:00+00:00", "execution_wall_cutoff": "2026-01-01T00:00:01+00:00"}
        envelope = directory / "completion.json"
        envelope.write_bytes(producer.canonical({"completion": forged,
            "signature": base64.b64encode(b"x" * 64).decode()}))
        envelope.chmod(0o600)
        with pytest.raises(ValueError, match="original_producer_signature_invalid"):
            producer.verify_completion(directory, observed, "a" * 64,
                maximum_output=4096, expected_deadline=deadline)
        with pytest.raises(ValueError, match="original_producer_completion_binding"):
            producer.verify_completion(directory, observed, "a" * 64,
                maximum_output=4096, expected_deadline=deadline + 1)
    finally:
        parent.close()
        if guard is not None:
            os.close(guard)
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=5)


def test_original_command_eof_never_spawns_next_command(tmp_path, monkeypatch):
    parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    control = producer.ProducerControl(child, "a" * 64, time.monotonic() + 5)
    monkeypatch.setattr(repo_supervisor, "ORIGINAL_PRODUCER", control)
    marker = tmp_path / "must-not-exist"
    parent.close()
    try:
        with pytest.raises((ValueError, OSError)):
            repo_supervisor.run_command([sys.executable, "-c",
                "from pathlib import Path; Path(" + repr(str(marker)) + ").write_text('bad')"],
                tmp_path, dict(os.environ), time.monotonic() + 3, stream_limit=4096)
        assert control.interrupted
        assert not marker.exists()
    finally:
        child.close()


@pytest.fixture
def in_process_subreaper():
    """The production supervisor's subreaper, in this test process for one
    test only: the flag is process-wide, so it is put back afterwards (#1223)."""
    from tests.support.leaks import child_subreaper, set_child_subreaper
    before = child_subreaper()
    repo_supervisor.enable_subreaper()
    try:
        yield
    finally:
        if before is not None:
            set_child_subreaper(before)


def test_original_command_ordinal_ack_runs_real_command(tmp_path, monkeypatch, in_process_subreaper):
    parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    control = producer.ProducerControl(child, "a" * 64, time.monotonic() + 5)
    monkeypatch.setattr(repo_supervisor, "ORIGINAL_PRODUCER", control)
    requests = []
    def authorize():
        message = producer.receive(parent, time.monotonic() + 5)
        requests.append(message)
        producer.send(parent, {**message, "kind": "command_ack"})
    thread = threading.Thread(target=authorize)
    thread.start()
    try:
        result = repo_supervisor.run_command([sys.executable, "-c", "print('actual-command')"],
            tmp_path, dict(os.environ), time.monotonic() + 3, stream_limit=4096)
        thread.join(timeout=5)
        assert not thread.is_alive()
        assert requests[0]["ordinal"] == 1
        assert result["exit_code"] == 0
        assert result["stdout"] == b"actual-command\n"
    finally:
        parent.close()
        child.close()


def test_unregistered_copied_owner_is_denied():
    from types import SimpleNamespace
    owner = producer.OriginalProducerOwner("job", "iteration", -1, lambda _: None, lambda _: True)
    with pytest.raises(ValueError, match="actual_original_producer_owner_required"):
        producer.assert_original_producer_owner(owner, SimpleNamespace(job_id="job",
            iteration_binding=SimpleNamespace(iteration_id="iteration")))
    ready = producer.OriginalProducerReady("a" * 64, "copied", "n", 1, "1", "boot", (1, 1), (1, 2))
    with pytest.raises(ValueError, match="actual_original_producer_ready_required"):
        producer.assert_original_producer_ready(owner, ready)
    with pytest.raises(ValueError, match="actual_original_producer_command_required"):
        producer.assert_original_producer_command(owner, producer.OriginalProducerCommand("a" * 64, 1, "b" * 64))
    with pytest.raises(ValueError, match="actual_original_producer_physical_completion_required"):
        producer.original_producer_completion_result(producer._OriginalProducerPhysicalCompletion())


def test_durable_reader_rejects_symlink_and_replaced_output(tmp_path):
    root = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        producer.write_once(root, "output", b"original", maximum=32)
        with pytest.raises(ValueError):
            producer.write_once(root, "output", b"replacement", maximum=32)
        (tmp_path / "link").symlink_to(tmp_path / "output")
        with pytest.raises(OSError):
            producer.read_file(root, "link", 32)
        assert producer.read_file(root, "output", 32) == b"original"
    finally:
        os.close(root)


async def _assert_actual_protected_cleanup_artifact_bindings(flow, *, count):
    import hashlib
    from src.workflows import repo_repair_source as source
    from src.workflows import repo_repair_source_recovery as recovery
    from src.workflows.job_runtime import _canonical, _digest
    from src.workflows.repo_repair import RepoRepairError
    service = flow["service"].repository_source_service
    async with flow["factory"]() as db:
        root = await flow["jobs"]._fetch(db, flow["root_id"])
        before = root.model_dump_json()
        history = json.loads(root.checkpoint_receipts_json)
        assert source.read_repository_inventory(root)["schema"] == "repository.checkpoint_inventory.v4"
        for index in range(1, count + 1):
            registration = recovery.read_registered_repository_producer(root, iteration_index=index)
            identity = registration["iteration_id"]
            cleanup = source._repository_record(root, "repository:cleanup:" + identity)
            readback = source._repository_record(root, "repository:readback:" + identity)
            raw = service._read_private_artifact(cleanup["artifact_ref"], expected_digest=cleanup["artifact_digest"])
            envelope = json.loads(raw)
            assert set(envelope) == {"schema", "recovery_commitment", "physical_projection",
                "source_completion_cas", "source_append_metadata"}
            recovery._validate_cleanup_artifact_version(root, envelope)
            assert envelope["schema"] == "repository.original_cleanup_artifact.v2"
            assert _canonical(envelope).encode() == raw
            assert hashlib.sha256(raw).hexdigest() == cleanup["artifact_digest"]
            assert envelope["source_completion_cas"] == cleanup["source_completion_cas"] == readback["source_completion_cas"]
            assert envelope["source_completion_cas"]["iteration_id"] == identity
            assert envelope["recovery_commitment"]["before_revision"] == envelope["source_completion_cas"]["before_revision"]
            metadata = envelope["source_append_metadata"]
            assert len(metadata) == 2 and all(set(item) == {"checkpoint_id", "safe", "created_at"} for item in metadata)
            for item, payload in zip(metadata, (cleanup, readback)):
                wrappers = [entry for entry in history if entry["checkpoint_id"] == item["checkpoint_id"]]
                assert wrappers == [{**item, "payload": payload, "state_digest": _digest(payload)}]
            legacy = {key: envelope[key] for key in ("physical_projection", "source_completion_cas", "source_append_metadata")}
            legacy_digest = hashlib.sha256(_canonical(legacy).encode()).hexdigest()
            assert legacy_digest != cleanup["artifact_digest"]
            with pytest.raises(RepoRepairError) as denied:
                service._read_private_artifact(cleanup["artifact_ref"], expected_digest=legacy_digest)
            assert denied.value.code == "private_artifact_digest_changed"
            assert service._read_private_artifact(cleanup["artifact_ref"], expected_digest=cleanup["artifact_digest"]) == raw
        assert root.model_dump_json() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("language", ["test_python", "test_node"])
async def test_actual_source_bundle_staging_holds_guard_and_revokes_physical_witness(
        accounting_db, monkeypatch, language, repository_admission_signer):
    from tests.test_repo_work_task_publication import _actual_source_callback_journey
    from src.workflows.repo_repair_source_recovery import read_registered_repository_producer
    flow = await _actual_source_callback_journey(accounting_db, monkeypatch, False, language)
    await _assert_actual_protected_cleanup_artifact_bindings(flow, count=1)
    async with flow["factory"]() as db:
        run = await flow["jobs"]._fetch(db, flow["root_id"])
        registration = read_registered_repository_producer(run, iteration_index=1)
    # This is the actual canonical registration and original signed file bundle.
    # Physical staging alone supplies no current Source/SQL authority.
    with producer.stage_original_producer_completion(registration) as witness:
        result = producer.original_producer_completion_result(witness)
        assert registration["schema"] == producer.PROFILE_V2
        assert result["original_producer_completion"]["schema"] == producer.COMPLETION_V2
        proof = json.loads((Path(registration["directory_path"]) / producer.DURABILITY_FILE).read_bytes())
        assert proof["durability"]["registration_digest"] == producer.digest(producer.canonical(registration))
        assert proof["durability"]["completion_sha256"] == producer.digest(
            (Path(registration["directory_path"]) / "completion.json").read_bytes())
        assert result["original_producer_completion"]["finished_monotonic"] <= proof["durability"]["observed_after_fsync_monotonic"] < registration["monotonic_deadline"]
        assert producer._utc_observation(proof["durability"]["observed_after_fsync_wall"]) < producer.datetime.fromisoformat(registration["original_deadline_at"])
        assert producer.original_producer_result_registration(result) == registration
        with pytest.raises(ValueError, match="actual_original_producer_result_required"):
            producer.original_producer_result_registration(dict(result))
        assert result["original_producer_completion"]["outcome"] == "completed_requested_checks"
        assert result["status"] == "succeeded"
        assert "live_parent_transport" not in result
        assert "iteration_cleanup_witness" not in result
        contender = os.open(registration["guard_path"], os.O_RDWR | os.O_NOFOLLOW)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(contender)
    with pytest.raises(ValueError, match="actual_original_producer_physical_completion_required"):
        producer.original_producer_completion_result(witness)
    with pytest.raises(ValueError, match="actual_original_producer_result_required"):
        producer.original_producer_result_registration(result)
    proof_path = Path(registration["directory_path"]) / producer.DURABILITY_FILE
    proof_raw = proof_path.read_bytes()
    hidden = proof_path.with_name("missing-durability-for-negative")
    try:
        proof_path.rename(hidden)
        with pytest.raises(FileNotFoundError):
            with producer.stage_original_producer_completion(registration):
                pytest.fail("missing original proof accepted")
    finally:
        hidden.rename(proof_path)
    try:
        changed = json.loads(proof_raw)
        changed["durability"]["nonce"] = "f" * 64
        proof_path.write_bytes(producer.canonical(changed))
        with pytest.raises(ValueError, match="original_producer_durability"):
            with producer.stage_original_producer_completion(registration):
                pytest.fail("changed original proof accepted")
    finally:
        proof_path.write_bytes(proof_raw)
    # Replacing a signed original output cannot mint another physical witness.
    output = Path(registration["directory_path"]) / "pytest.stdout"
    original = output.read_bytes()
    try:
        output.write_bytes(b"tampered actual output")
        with pytest.raises(ValueError, match="original_producer_output_changed"):
            with producer.stage_original_producer_completion(registration):
                pytest.fail("changed original output was accepted")
    finally:
        output.write_bytes(original)


@pytest.mark.asyncio
async def test_actual_node_passed_check_with_unapproved_output_is_not_completed_failure(
        accounting_db, monkeypatch, repository_admission_signer):
    from tests import test_repo_work_task_publication as journey
    from src.workflows import repo_repair_source as source
    from src.workflows.repo_repair_source_recovery import read_registered_repository_producer
    original_git = journey.git
    original_execute = source.execute_repository_iteration
    captured = {}

    def initialize_original_source(repository, *args):
        if args[:1] == ("init",):
            # Original operator-owned content, BEFORE Git/source admission seals.
            # The genuine staged requested test passes but writes an unapproved
            # file, triggering the fixed supervisor's post-test diff rejection.
            (repository / "tests/calculator.test.js").write_text(
                "require('node:assert/strict').equal(require('../calculator.js').add(1, 2), 3);\n"
                "require('node:fs').writeFileSync('unexpected.js', 'unapproved');\n")
        return original_git(repository, *args)

    async def observe_actual_source_result(*args, **kwargs):
        result = await original_execute(*args, **kwargs)
        captured.update(result=result, service=args[0], jobs=args[1], job_id=kwargs["job_id"])
        return result

    monkeypatch.setattr(journey, "git", initialize_original_source)
    monkeypatch.setattr(source, "execute_repository_iteration", observe_actual_source_result)
    # The existing success-only journey stops at its success assertion; the
    # assertions below examine the actual canonical Source result and bundle.
    with pytest.raises(AssertionError):
        await journey._actual_source_callback_journey(accounting_db, monkeypatch, False, "test_node")
    assert captured["result"]["status"] == "held_partial"
    assert "repository_review" not in captured["result"]
    assert "original_child_final" not in captured["result"]
    async with captured["jobs"]._session() as db:
        run = await captured["jobs"]._fetch(db, captured["job_id"])
        registration = read_registered_repository_producer(run, iteration_index=1)
    envelope = json.loads((Path(registration["directory_path"]) / "completion.json").read_bytes())
    body = envelope["completion"]
    assert body["outcome"] == "interrupted_prefix"
    assert body["manifest"]["status"] == "unknown_external_effect"
    assert body["manifest"]["reason"] == "node_unapproved_diff_path"
    assert body["manifest"]["commands"][0]["exit_code"] == 0
    assert body["manifest"]["cleanup_proven"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("language", ["test_python", "test_node"])
async def test_actual_three_iteration_group_keeps_same_live_guard_and_scope(
        accounting_db, monkeypatch, language, repository_admission_signer):
    import asyncio
    from dataclasses import replace
    from src.workflows import repo_repair_source_recovery as recovery
    from tests.test_repo_work_task_publication import _actual_source_callback_journey
    original_publish = recovery.publish_original_repository_completion
    checked = []

    async def observe_group(service, jobs, **kwargs):
        if kwargs["iteration_index"] == 3:
            result = kwargs["actual_result"]
            owner = producer.original_producer_live_owner(service, jobs, result)
            assert owner is kwargs["producer_owner"]
            with pytest.raises(ValueError):
                producer.original_producer_live_owner(service, jobs, dict(result))
            with pytest.raises(ValueError):
                producer.original_producer_live_owner(service, object(), result)
            async with jobs._session() as db:
                run = await jobs._fetch(db, kwargs["job_id"])
                registrations = [recovery.read_registered_repository_producer(run, iteration_index=index)
                    for index in (1, 2, 3)]
            guard_path = Path(registrations[2]["guard_path"])
            retained_path = guard_path.with_name(guard_path.name + ".retained-test")
            original_identity = os.fstat(owner.guard_fd)
            guard_path.rename(retained_path)
            try:
                for replacement in ("missing", "regular", "symlink"):
                    if replacement == "regular":
                        descriptor = os.open(guard_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
                        os.close(descriptor)
                    elif replacement == "symlink":
                        guard_path.symlink_to(retained_path)
                    try:
                        with pytest.raises(ValueError, match="original_producer_guard_changed"):
                            producer.original_producer_live_owner(service, jobs, result)
                        with pytest.raises(ValueError, match="original_producer_guard_changed"):
                            with producer.stage_original_producer_completion(registrations[2], owner=owner, result=result):
                                pytest.fail("changed named guard was accepted")
                        assert os.fstat(owner.guard_fd).st_ino == original_identity.st_ino
                    finally:
                        if replacement != "missing":
                            guard_path.unlink()
            finally:
                retained_path.rename(guard_path)
            assert producer.original_producer_live_owner(service, jobs, result) is owner
            with pytest.raises(ValueError):
                with producer.stage_original_producer_completion(registrations[2], owner=replace(owner), result=result):
                    pytest.fail("copied original owner was accepted")
            with producer.stage_original_producer_completion(registrations[2], owner=owner, result=result) as primary:
                def forbidden(*args, **kwargs):
                    raise AssertionError("filesystem/second flock used by the wrong phase")
                with monkeypatch.context() as scoped:
                    scoped.setattr(os, "fstat", forbidden)
                    producer.assert_original_producer_completion_scope(primary)
                async def borrowed_task():
                    with pytest.raises(ValueError, match="completion_scope_owner_changed"):
                        producer.assert_original_producer_completion_scope(primary)
                await asyncio.create_task(borrowed_task())
                wrong = json.loads(producer.canonical(registrations[0]))
                wrong["job_id"] += ":foreign"
                with pytest.raises(ValueError, match="related_registration_changed"):
                    producer.stage_original_producer_related_completion(primary, wrong)
                wrong = json.loads(producer.canonical(registrations[0]))
                wrong["ready"]["pid"] = os.getpid()
                with pytest.raises(ValueError, match="pending_original_producer"):
                    producer.stage_original_producer_related_completion(primary, wrong)
                wrong = json.loads(producer.canonical(registrations[0]))
                wrong["directory_path"] = registrations[2]["directory_path"]
                with pytest.raises(ValueError):
                    producer.stage_original_producer_related_completion(primary, wrong)
                envelope_path = Path(registrations[0]["directory_path"]) / "completion.json"
                original = envelope_path.read_bytes()
                try:
                    envelope = json.loads(original)
                    envelope["signature"] = base64.b64encode(b"x" * 64).decode()
                    envelope_path.write_bytes(producer.canonical(envelope))
                    with pytest.raises(ValueError, match="signature_invalid"):
                        producer.stage_original_producer_related_completion(primary, registrations[0])
                finally:
                    envelope_path.write_bytes(original)
                with monkeypatch.context() as scoped:
                    scoped.setattr(fcntl, "flock", forbidden)
                    related = [producer.stage_original_producer_related_completion(primary, registration)
                        for registration in registrations[:2]]
                for witness in related:
                    assert producer.original_producer_completion_result(witness)["original_producer_completion"]["outcome"] == "completed_requested_check_failure"
                    with monkeypatch.context() as scoped:
                        scoped.setattr(os, "fstat", forbidden)
                        producer.assert_original_producer_completion_scope(witness)
                with pytest.raises(ValueError, match="related_registration_changed"):
                    producer.stage_original_producer_related_completion(primary, registrations[0])
                fourth = json.loads(producer.canonical(registrations[0]))
                fourth["iteration_index"] = 4
                with pytest.raises(ValueError, match="related_registration_changed"):
                    producer.stage_original_producer_related_completion(primary, fourth)
                with pytest.raises(ValueError, match="physical_completion_required"):
                    producer.stage_original_producer_related_completion(related[0], registrations[2])
                contender = os.open(registrations[2]["guard_path"], os.O_RDWR | os.O_NOFOLLOW)
                try:
                    with pytest.raises(BlockingIOError):
                        fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(contender)
            # Closing the primary closes only its duplicate, not the Source lane.
            assert os.fstat(owner.guard_fd).st_ino == registrations[2]["ready"]["guard_identity"][1]
            for witness in [primary, *related]:
                with pytest.raises(ValueError, match="physical_completion_required"):
                    producer.assert_original_producer_completion_scope(witness)
            checked.append(language)
        return await original_publish(service, jobs, **kwargs)

    monkeypatch.setattr(recovery, "publish_original_repository_completion", observe_group)
    flow = await _actual_source_callback_journey(accounting_db, monkeypatch, True, language)
    await _assert_actual_protected_cleanup_artifact_bindings(flow, count=3)
    assert checked == [language]


@pytest.mark.parametrize('now', [8.0, 8.5, 9.0, 9.9])
def test_original_command_requires_cleanup_and_finalization_margin_before_dispatch(tmp_path, monkeypatch, now):
    from types import SimpleNamespace
    # Original D=10, physical cleanup D-1=9, command cutoff D-2=8.
    parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    control = producer.ProducerControl(child, 'a' * 64, 9.0)
    monkeypatch.setattr(repo_supervisor, 'ORIGINAL_PRODUCER', control)
    monkeypatch.setattr(repo_supervisor, 'CANCELLED', False)
    monkeypatch.setattr(repo_supervisor, 'time', SimpleNamespace(monotonic=lambda: now))
    spawned = []
    def forbidden_spawn(*args, **kwargs):
        spawned.append(True)
        raise AssertionError('insufficient-margin command must never dispatch')
    monkeypatch.setattr(repo_supervisor.subprocess, 'Popen', forbidden_spawn)
    try:
        with pytest.raises(ValueError, match='original_producer_command_reserve_exhausted'):
            repo_supervisor.run_command(['/usr/bin/git', '--version'], tmp_path, {}, 10.0, stream_limit=4096)
        assert spawned == [] and control.ordinal == 0 and control.authorized_commands == 0
    finally:
        parent.close()
        child.close()


def test_original_ack_cannot_consume_command_cleanup_margin(monkeypatch):
    from types import SimpleNamespace
    parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    control = producer.ProducerControl(child, 'a' * 64, 9.0)
    clock = {'now': 7.5}
    monkeypatch.setattr(producer, 'time', SimpleNamespace(monotonic=lambda: clock['now']))
    receive = producer.receive
    deadlines = []
    def acknowledge_then_expire(channel, deadline):
        assert channel is child
        deadlines.append(deadline)
        request = receive(parent, deadline)
        producer.send(parent, {**request, 'kind': 'command_ack'})
        reply = receive(channel, deadline)
        clock['now'] = 8.0
        return reply
    monkeypatch.setattr(producer, 'receive', acknowledge_then_expire)
    try:
        with pytest.raises(ValueError, match='original_producer_command_reserve_exhausted'):
            control.authorize(['/usr/bin/git', '--version'])
        assert deadlines == [8.0]
        assert control.no_spawn and control.interrupted and control.authorized_commands == 0
    finally:
        parent.close()
        child.close()


def test_original_post_ack_schedule_delay_never_spawns(tmp_path, monkeypatch):
    from types import SimpleNamespace
    parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    control = producer.ProducerControl(child, 'a' * 64, 9.0)
    monkeypatch.setattr(producer, 'time', SimpleNamespace(monotonic=lambda: 7.5))
    supervisor_times = iter([7.5, 8.0])
    monkeypatch.setattr(repo_supervisor, 'time', SimpleNamespace(monotonic=lambda: next(supervisor_times)))
    monkeypatch.setattr(repo_supervisor, 'ORIGINAL_PRODUCER', control)
    monkeypatch.setattr(repo_supervisor, 'CANCELLED', False)
    receive = producer.receive
    def acknowledge(channel, deadline):
        request = receive(parent, deadline)
        producer.send(parent, {**request, 'kind': 'command_ack'})
        return receive(channel, deadline)
    monkeypatch.setattr(producer, 'receive', acknowledge)
    spawned = []
    def forbidden_spawn(*args, **kwargs):
        spawned.append(True)
        raise AssertionError('expired post-ACK window must never dispatch')
    monkeypatch.setattr(repo_supervisor.subprocess, 'Popen', forbidden_spawn)
    try:
        with pytest.raises(ValueError, match='original_producer_command_reserve_exhausted'):
            repo_supervisor.run_command(['/usr/bin/git', '--version'], tmp_path, {}, 10.0, stream_limit=4096)
        assert control.authorized_commands == 1 and spawned == []
    finally:
        parent.close()
        child.close()


@pytest.mark.parametrize('now', [9.0, 9.5, 9.9])
def test_original_finalizer_cannot_start_in_serialization_reserve(monkeypatch, now):
    from types import SimpleNamespace
    from src.execution import repo_original_producer_finalizer as finalizer
    monkeypatch.setattr(finalizer, 'time', SimpleNamespace(monotonic=lambda: now))
    # No stage/runtime DTO can authorize physical work after D-1.
    with pytest.raises(ValueError, match='original_producer_cleanup_deadline'):
        finalizer.finalize_original_outputs({'deadline_at': 10.0}, None)


def _durability_parser_case():
    """Local signer ONLY for schema/I/O mechanics; no Source/SQL authority."""
    from datetime import datetime, timezone, timedelta
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    key = Ed25519PrivateKey.generate()
    wall = datetime.now(timezone.utc)
    cutoff = wall + timedelta(days=1)
    admission = b"original parser-only admission"
    material = producer.canonical({"completion": "parser-only material", "signature": "not authority"})
    ready = producer.OriginalProducerReady(producer.digest(admission),
        base64.b64encode(key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode(),
        "a" * 64, 1, "1", "parser-boot", (1, 2), (3, 4))
    registration = {"schema": producer.PROFILE_V2, "ready": ready.projection(),
        "ready_digest": producer.digest(producer.canonical(ready.projection())),
        "admission_digest": producer.digest(admission), "monotonic_deadline": 10.0,
        "execution_deadline_at": cutoff.isoformat(), "original_deadline_at": cutoff.isoformat()}
    body = {"schema": producer.DURABILITY, "completion_sha256": producer.digest(material),
        "registration_digest": producer.digest(producer.canonical(registration)),
        "admission_digest": producer.digest(admission), "ready_digest": registration["ready_digest"],
        "boot_id": ready.boot_id, "nonce": ready.nonce, "observed_after_fsync_monotonic": 2.0,
        "deadline_monotonic": 10.0, "observed_after_fsync_wall": wall.isoformat(),
        "execution_wall_cutoff": cutoff.isoformat(), "original_deadline_at": cutoff.isoformat()}
    return key, body, registration, ready, admission, material, cutoff


def _parser_signed_proof(key, body, *, domain=None):
    return producer.canonical({"durability": body,
        "signature": base64.b64encode(key.sign((domain or producer.DURABILITY_DOMAIN) + producer.canonical(body))).decode()})


def test_durability_parser_accepts_exact_evidence_without_issuing_authority():
    key, body, registration, ready, admission, material, _ = _durability_parser_case()
    raw = _parser_signed_proof(key, body)
    assert producer._verify_durability(raw, material, registration, ready, admission) == body
    with pytest.raises(ValueError, match="actual_original_producer_result_required"):
        producer.original_producer_result_registration({"original_producer_ready": ready})


@pytest.mark.parametrize("field,value", [
    ("schema", "repository.original_producer_durability.v2"), ("extra", "unexpected"),
    ("completion_sha256", "f" * 64), ("registration_digest", "f" * 64),
    ("admission_digest", "f" * 64), ("ready_digest", "f" * 64), ("nonce", "f" * 64),
    ("boot_id", "foreign"), ("boot_id", ""), ("boot_id", "b" * 129),
    ("observed_after_fsync_monotonic", True), ("observed_after_fsync_monotonic", float("nan")),
    ("observed_after_fsync_monotonic", float("inf")), ("observed_after_fsync_monotonic", 0),
    ("observed_after_fsync_monotonic", 10.0), ("deadline_monotonic", True),
    ("deadline_monotonic", 11.0), ("observed_after_fsync_wall", "2026-01-01T00:00:00"),
    ("observed_after_fsync_wall", "2026-01-01T00:00:00Z"),
    ("observed_after_fsync_wall", "2999-01-01T00:00:00+00:00"),
    ("execution_wall_cutoff", "2999-01-01T00:00:00+00:00"),
    ("original_deadline_at", "2999-01-01T00:00:00+00:00"),
])
def test_durability_parser_rejects_signed_schema_binding_or_late_observation(field, value):
    key, body, registration, ready, admission, material, _ = _durability_parser_case()
    body[field] = value
    with pytest.raises(ValueError, match="original_producer_durability"):
        producer._verify_durability(_parser_signed_proof(key, body), material, registration, ready, admission)


@pytest.mark.parametrize("change", ["missing", "duplicate", "noncanonical", "wrong_domain", "wrong_key", "short_signature", "oversize"])
def test_durability_parser_rejects_envelope_and_signer_substitution(change):
    key, body, registration, ready, admission, material, _ = _durability_parser_case()
    raw = _parser_signed_proof(key, body)
    if change == "missing":
        del body["nonce"]
        raw = _parser_signed_proof(key, body)
    elif change == "duplicate":
        raw = raw[:-1] + b',"signature":"duplicate"}'
    elif change == "noncanonical":
        raw = b" " + raw
    elif change == "wrong_domain":
        raw = _parser_signed_proof(key, body, domain=producer.DOMAIN_V2)
    elif change == "wrong_key":
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        raw = _parser_signed_proof(Ed25519PrivateKey.generate(), body)
    elif change == "short_signature":
        envelope = json.loads(raw)
        envelope["signature"] = base64.b64encode(b"short").decode()
        raw = producer.canonical(envelope)
    else:
        raw = b" " * (producer.MAX_DURABILITY + 1)
    with pytest.raises(ValueError, match="original_producer"):
        producer._verify_durability(raw, material, registration, ready, admission)


@pytest.mark.parametrize("late_operation", ["open", "write", "file_fsync", "link", "unlink", "directory_fsync"])
def test_durability_writer_never_initiates_next_proof_syscall_after_late_return(tmp_path, monkeypatch, late_operation):
    key, body, registration, ready, admission, material, cutoff = _durability_parser_case()
    raw = _parser_signed_proof(key, body)
    directory = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    clock = {"now": 1.0}
    operations = []
    monkeypatch.setattr(producer.time, "monotonic", lambda: clock["now"])
    originals = {name: getattr(os, name) for name in ("open", "write", "fsync", "link", "unlink")}
    def observe(name, *args, **kwargs):
        label = ("directory_fsync" if args[0] == directory else "file_fsync") if name == "fsync" else name
        operations.append(label)
        returned = originals[name](*args, **kwargs)
        if label == late_operation:
            clock["now"] = 10.0
        return returned
    for name in originals:
        monkeypatch.setattr(producer.os, name, lambda *args, _name=name, **kwargs: observe(_name, *args, **kwargs))
    try:
        with pytest.raises(ValueError, match="original_producer_durability_deadline"):
            producer._write_durability_once(directory, raw, deadline=10.0,
                execution_cutoff=cutoff, original_cutoff=cutoff)
        expected = ["open", "write", "file_fsync", "link", "unlink", "directory_fsync"]
        assert operations == expected[:expected.index(late_operation) + 1]
        if late_operation in {"unlink", "directory_fsync"}:
            # Historical observation is timely even though LIVE persistence returns late.
            literal = (tmp_path / producer.DURABILITY_FILE).read_bytes()
            assert producer._verify_durability(literal, material, registration, ready, admission) == body
            assert (tmp_path / producer.DURABILITY_FILE).stat().st_nlink == 1
        elif late_operation in {"open", "write", "file_fsync"}:
            assert not (tmp_path / producer.DURABILITY_FILE).exists()
        else:
            assert (tmp_path / producer.DURABILITY_FILE).stat().st_nlink == 2
    finally:
        os.close(directory)


def test_durability_writer_timely_single_write_does_not_replace_or_retry(tmp_path):
    key, body, _, _, _, _, cutoff = _durability_parser_case()
    raw = _parser_signed_proof(key, body)
    directory = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        deadline = time.monotonic() + 5
        producer._write_durability_once(directory, raw, deadline=deadline, execution_cutoff=cutoff, original_cutoff=cutoff)
        assert producer.read_file(directory, producer.DURABILITY_FILE, producer.MAX_DURABILITY) == raw
        with pytest.raises(FileExistsError):
            producer._write_durability_once(directory, raw, deadline=deadline, execution_cutoff=cutoff, original_cutoff=cutoff)
        assert producer.read_file(directory, producer.DURABILITY_FILE, producer.MAX_DURABILITY) == raw
    finally:
        os.close(directory)


@pytest.mark.parametrize("expired_bound", ["execution", "root"])
def test_durability_writer_checks_both_wall_cutoffs_before_first_proof_io(tmp_path, monkeypatch, expired_bound):
    from datetime import datetime, timezone, timedelta
    key, body, _, _, _, _, future = _durability_parser_case()
    expired = datetime.now(timezone.utc) - timedelta(seconds=1)
    directory = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    calls = []
    def forbidden_open(*args, **kwargs):
        calls.append(args)
        raise AssertionError("expired proof initiated I/O")
    monkeypatch.setattr(producer.os, "open", forbidden_open)
    try:
        with pytest.raises(ValueError, match="original_producer_durability_deadline"):
            producer._write_durability_once(directory, _parser_signed_proof(key, body), deadline=time.monotonic() + 5,
                execution_cutoff=expired if expired_bound == "execution" else future,
                original_cutoff=expired if expired_bound == "root" else future)
        assert calls == []
    finally:
        os.close(directory)


@pytest.mark.parametrize("failed_operation", ["write", "file_fsync", "link", "unlink", "directory_fsync"])
def test_durability_writer_storage_failure_stops_without_retry(tmp_path, monkeypatch, failed_operation):
    key, body, _, _, _, _, cutoff = _durability_parser_case()
    directory = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    operations = []
    originals = {name: getattr(os, name) for name in ("write", "fsync", "link", "unlink")}
    def observe(name, *args, **kwargs):
        label = ("directory_fsync" if args[0] == directory else "file_fsync") if name == "fsync" else name
        operations.append(label)
        if label == failed_operation:
            raise OSError("original proof storage fault")
        return originals[name](*args, **kwargs)
    for name in originals:
        monkeypatch.setattr(producer.os, name, lambda *args, _name=name, **kwargs: observe(_name, *args, **kwargs))
    try:
        with pytest.raises(OSError, match="original proof storage fault"):
            producer._write_durability_once(directory, _parser_signed_proof(key, body), deadline=time.monotonic() + 5,
                execution_cutoff=cutoff, original_cutoff=cutoff)
        sequence = ["write", "file_fsync", "link", "unlink", "directory_fsync"]
        assert operations == sequence[:sequence.index(failed_operation) + 1]
    finally:
        os.close(directory)


# ── Dispatch marker and clock-free restart verification (#1063, ADR-043) ──


@pytest.mark.asyncio
async def test_actual_producer_writes_signed_dispatch_marker_before_the_first_command(
        accounting_db, monkeypatch, repository_admission_signer):
    from tests.test_repo_work_task_publication import _actual_source_callback_journey
    from src.workflows.repo_repair_source_recovery import read_registered_repository_producer
    real_run = producer.run_original_producer
    real_receive = producer.receive
    first_command = []

    def run(executor, job, *, stage, owner, **kwargs):
        directory = stage.parent / "original-producers" / owner.iteration_id

        def receive(control, deadline):
            message = real_receive(control, deadline)
            # Synchronised on the producer's first real command request: the
            # marker must already be durable when it arrives.
            if message.get("kind") == "command" and not first_command:
                first_command.append((message["ordinal"], (directory / producer.DISPATCH_FILE).is_file()))
            return message
        monkeypatch.setattr(producer, "receive", receive)
        try:
            return real_run(executor, job, stage=stage, owner=owner, **kwargs)
        finally:
            monkeypatch.setattr(producer, "receive", real_receive)

    monkeypatch.setattr(producer, "run_original_producer", run)
    flow = await _actual_source_callback_journey(accounting_db, monkeypatch, False, "test_python")
    assert first_command == [(1, True)]
    async with flow["factory"]() as db:
        run_row = await flow["jobs"]._fetch(db, flow["root_id"])
        registration = read_registered_repository_producer(run_row, iteration_index=1)
    directory = Path(registration["directory_path"])
    admission = json.loads((directory / "admission.json").read_bytes())
    assert admission["original_producer"]["dispatch_marker"] == producer.DISPATCH_FILE
    values = dict(registration["ready"])
    for name in ("directory_identity", "guard_identity"):
        values[name] = tuple(values[name])
    ready = producer.OriginalProducerReady(**values)
    registration_digest = producer.digest(producer.canonical(registration))
    assert producer.dispatch_marker_present(directory, directory_identity=ready.directory_identity)
    assert producer.verify_dispatch_marker(directory, ready, registration_digest) == {
        "schema": producer.DISPATCH, "registration_digest": registration_digest,
        "ready_digest": registration["ready_digest"], "nonce": ready.nonce}
    with pytest.raises(ValueError, match="original_producer_dispatch_binding"):
        producer.verify_dispatch_marker(directory, ready, "f" * 64)
    marker = directory / producer.DISPATCH_FILE
    raw = marker.read_bytes()
    try:
        envelope = json.loads(raw)
        envelope["signature"] = base64.b64encode(b"x" * 64).decode()
        marker.write_bytes(producer.canonical(envelope))
        with pytest.raises(ValueError, match="original_producer_dispatch_signature_invalid"):
            producer.verify_dispatch_marker(directory, ready, registration_digest)
        # An unverifiable marker is still present: possibly dispatched.
        assert producer.dispatch_marker_present(directory)
    finally:
        marker.write_bytes(raw)
    # The restart verifier accepts the actual completion, also without durability.json.
    maximum = admission["original_producer"]["max_output_bytes"]
    body, outputs = producer.verify_completion_for_restart(registration, maximum_output=maximum)
    assert body["registration_digest"] == registration_digest and "manifest.json" in outputs
    proof = directory / producer.DURABILITY_FILE
    hidden = proof.with_name("hidden-durability-for-restart")
    proof.rename(hidden)
    try:
        assert producer.verify_completion_for_restart(registration, maximum_output=maximum)[0] == body
        # The live path still requires the attestation.
        with pytest.raises(FileNotFoundError) as missing:
            with producer.stage_original_producer_completion(registration):
                pytest.fail("missing original proof accepted")
        assert missing.value.filename == producer.DURABILITY_FILE
    finally:
        hidden.rename(proof)


def _restart_bundle(tmp_path, *, late=False, registration_changes=None):
    """A signed v2 bundle with no durability.json; ``late`` signs a body finished after its cutoffs."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    directory = tmp_path / "producer"
    directory.mkdir(mode=0o700)
    directory.chmod(0o700)
    cutoff, original = "2026-01-01T00:00:01+00:00", "2026-01-01T00:00:02+00:00"
    admission = producer.canonical({"deadline_at": 100.0, "original_producer": {"schema": producer.PROFILE_V2,
        "durability_filename": producer.DURABILITY_FILE, "original_deadline_at": original,
        "dispatch_marker": producer.DISPATCH_FILE, "max_output_bytes": 4096}})
    key = Ed25519PrivateKey.generate()
    metadata = os.stat(directory)
    ready = producer.OriginalProducerReady(producer.digest(admission),
        base64.b64encode(key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode(),
        "a" * 64, 4242, "1234", "boot", (metadata.st_dev, metadata.st_ino), (1, 2))
    registration = {"schema": producer.PROFILE_V2, "directory_path": str(directory),
        "ready": ready.projection(), "ready_digest": producer.digest(producer.canonical(ready.projection())),
        "admission_digest": producer.digest(admission), "monotonic_deadline": 100.0,
        "execution_deadline_at": cutoff, "original_deadline_at": original, **(registration_changes or {})}
    manifest = {"status": "succeeded", "supervisor_transport": {"transport_kind": "original_producer_durable_v2"}}
    outputs = {"manifest.json": producer.canonical(manifest), "readback.json": producer.canonical(manifest),
        "diff.patch": b"", "pytest.stdout": b"1 passed\n", "pytest.stderr": b""}
    body = {"schema": producer.COMPLETION_V2, "ready": ready.projection(),
        "registration_digest": producer.digest(producer.canonical(registration)),
        "admission_digest": ready.admission_digest, "outcome": "completed_requested_checks",
        "manifest": manifest,
        "outputs": {name: {"sha256": producer.digest(raw), "size_bytes": len(raw)} for name, raw in outputs.items()},
        "finished_monotonic": 150.0 if late else 50.0, "deadline_monotonic": 100.0,
        "finished_wall": "2026-01-01T00:00:05+00:00" if late else "2026-01-01T00:00:00+00:00",
        "execution_wall_cutoff": cutoff}
    completion = producer.canonical({"completion": body,
        "signature": base64.b64encode(key.sign(producer.DOMAIN_V2 + producer.canonical(body))).decode()})
    root = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        producer.write_once(root, "admission.json", admission, maximum=producer.MAX_ENVELOPE)
        for name, raw in outputs.items():
            producer.write_once(root, name, raw, maximum=4096)
        producer.write_once(root, "completion.json", completion, maximum=producer.MAX_ENVELOPE)
    finally:
        os.close(root)
    return directory, ready, registration, body


def test_restart_verifier_accepts_a_completion_without_durability(tmp_path):
    directory, ready, registration, body = _restart_bundle(tmp_path)
    assert not (directory / producer.DURABILITY_FILE).exists()
    verified, outputs = producer.verify_completion_for_restart(registration, maximum_output=4096)
    assert verified == body
    assert outputs["pytest.stdout"] == b"1 passed\n"
    # The live verifier still requires the durability attestation.
    with pytest.raises(FileNotFoundError) as missing:
        producer.verify_completion(directory, ready, producer.digest(producer.canonical(registration)),
            maximum_output=4096, expected_deadline=100.0, expected_registration=registration)
    assert missing.value.filename == producer.DURABILITY_FILE


def test_restart_verifier_still_refuses_a_body_signed_after_its_own_cutoffs(tmp_path):
    # These compare values inside the signed body, never the current time; a
    # real producer refuses to sign such a body, so it is never adopted.
    _directory, _ready, registration, _body = _restart_bundle(tmp_path, late=True)
    with pytest.raises(ValueError, match="original_producer_completion_binding"):
        producer.verify_completion_for_restart(registration, maximum_output=4096)


def test_restart_verifier_binds_the_registered_ready_digest(tmp_path):
    # Even a completion signed over this registration is refused when the
    # registration's ready digest is not the ready record's.
    _directory, _ready, registration, _body = _restart_bundle(tmp_path,
        registration_changes={"ready_digest": "f" * 64})
    with pytest.raises(ValueError, match="original_producer_completion_registration"):
        producer.verify_completion_for_restart(registration, maximum_output=4096)


def _resign_with_other_key(directory, registration):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    path = directory / "completion.json"
    body = json.loads(path.read_bytes())["completion"]
    other = Ed25519PrivateKey.generate()
    path.write_bytes(producer.canonical({"completion": body,
        "signature": base64.b64encode(other.sign(producer.DOMAIN_V2 + producer.canonical(body))).decode()}))
    return registration


def _change_output(directory, registration):
    (directory / "pytest.stdout").write_bytes(b"0 passed\n")
    return registration


def _replace_directory(directory, registration):
    import shutil
    moved = directory.with_name("moved-producer")
    directory.rename(moved)
    directory.mkdir(mode=0o700)
    directory.chmod(0o700)
    for entry in moved.iterdir():
        shutil.copy2(entry, directory / entry.name)
    return registration


def _change_registration(directory, registration):
    return {**registration, "execution_deadline_at": "2026-01-01T00:00:09+00:00"}


def _change_registered_ready(directory, registration):
    return {**registration, "ready": {**registration["ready"], "pid": 4243}}


def _change_admission(directory, registration):
    path = directory / "admission.json"
    path.write_bytes(path.read_bytes().replace(b"100.0", b"101.0"))
    return registration


def _v1_registration(directory, registration):
    return {**registration, "schema": producer.PROFILE}


@pytest.mark.parametrize("tamper,code", [
    (_resign_with_other_key, "original_producer_signature_invalid"),
    (_change_output, "original_producer_output_changed"),
    (_replace_directory, "original_producer_directory_changed"),
    (_change_registration, "original_producer_completion_binding"),
    (_change_registered_ready, "original_producer_completion_binding"),
    (_change_admission, "original_producer_admission_changed"),
    (_v1_registration, "original_producer_ownerless_v2_required"),
])
def test_restart_verifier_rejects_tampering(tmp_path, tamper, code):
    directory, _ready, registration, _body = _restart_bundle(tmp_path)
    changed = tamper(directory, registration)
    with pytest.raises(ValueError, match=code):
        producer.verify_completion_for_restart(changed, maximum_output=4096)


def test_dispatch_marker_verifier_rejects_a_marker_signed_by_another_key(tmp_path):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    directory, ready, registration, _body = _restart_bundle(tmp_path)
    assert not producer.dispatch_marker_present(directory)
    registration_digest = producer.digest(producer.canonical(registration))
    marker = {"schema": producer.DISPATCH, "registration_digest": registration_digest,
        "ready_digest": registration["ready_digest"], "nonce": ready.nonce}
    other = Ed25519PrivateKey.generate()
    root = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        producer.write_once(root, producer.DISPATCH_FILE, producer.canonical({"dispatch": marker,
            "signature": base64.b64encode(other.sign(producer.DISPATCH_DOMAIN + producer.canonical(marker))).decode()}),
            maximum=producer.MAX_DISPATCH)
    finally:
        os.close(root)
    assert producer.dispatch_marker_present(directory, directory_identity=ready.directory_identity)
    with pytest.raises(ValueError, match="original_producer_dispatch_signature_invalid"):
        producer.verify_dispatch_marker(directory, ready, registration_digest)


def _start_marker_producer(tmp_path, spawned, *, dispatch_marker):
    """A real producer process on a minimal v2 admission (as in the first test), via ``spawned``."""
    from datetime import datetime, timezone, timedelta
    directory = tmp_path / "durable"
    directory.mkdir(mode=0o700)
    guard = os.open(tmp_path / "guard", os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
    fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
    parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    request = directory / "admission.json"
    wall_cutoff = (datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat()
    request.write_bytes(producer.canonical({"deadline_at": time.monotonic() + 30,
        "original_producer": {"schema": producer.PROFILE_V2, "original_deadline_at": wall_cutoff,
            "durability_filename": producer.DURABILITY_FILE, "dispatch_marker": dispatch_marker,
            "directory": str(directory), "nonce": producer.secrets.token_hex(32),
            "sources": producer.original_producer_sources(),
            "job": {"execution_deadline_at": wall_cutoff}}}))
    request.chmod(0o600)
    try:
        process = spawned.popen([sys.executable, "-I", "-B", producer.__file__, str(request),
            str(child.fileno()), str(guard)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, pass_fds=(child.fileno(), guard), start_new_session=True)
    finally:
        child.close()
        os.close(guard)
    return directory, parent, process


def test_planted_dispatch_marker_stops_the_producer_before_any_command(tmp_path, spawned):
    directory, parent, process = _start_marker_producer(tmp_path, spawned, dispatch_marker=producer.DISPATCH_FILE)
    planted = directory / producer.DISPATCH_FILE
    planted.write_bytes(b"planted-not-the-producer-marker")
    planted.chmod(0o600)
    try:
        ready = producer.receive(parent, time.monotonic() + 30)
        assert ready["kind"] == "ready"
        projection = {key: value for key, value in ready.items() if key != "kind"}
        producer.send(parent, {"kind": "registered", "registration_digest": "a" * 64,
            "ready_digest": producer.digest(producer.canonical(projection))})
        # The next thing the producer does is exit: never a command request.
        with pytest.raises(ValueError, match="original_producer_parent_eof"):
            producer.receive(parent, time.monotonic() + 30)
        _stdout, stderr = process.communicate(timeout=30)
    finally:
        parent.close()
    assert process.returncode != 0
    assert b"original_producer_immutable_output_changed" in stderr
    assert planted.read_bytes() == b"planted-not-the-producer-marker"
    assert not (directory / "completion.json").exists()


def test_wrong_dispatch_marker_value_is_refused_before_ready(tmp_path, spawned):
    directory, parent, process = _start_marker_producer(tmp_path, spawned, dispatch_marker="other.json")
    try:
        with pytest.raises(ValueError, match="original_producer_parent_eof"):
            producer.receive(parent, time.monotonic() + 30)
        _stdout, stderr = process.communicate(timeout=30)
    finally:
        parent.close()
    assert process.returncode != 0
    assert b"original_producer_admission_version" in stderr
    assert sorted(path.name for path in directory.iterdir()) == ["admission.json"]


def test_the_producer_keeps_its_lane_guard_until_the_kernel_closes_it_at_exit():
    """#1063 slice 3, ADR-043: a free lane must mean the producer exited, not that
    it reached its cleanup. Nothing in ``child_main`` closes or unlocks the guard."""
    import ast
    import inspect
    import textwrap
    tree = ast.parse(textwrap.dedent(inspect.getsource(producer.child_main)))
    touching = [ast.unparse(node) for node in ast.walk(tree) if isinstance(node, ast.Call)
        and any(isinstance(arg, ast.Name) and arg.id == "guard_fd" for arg in node.args)
        and ast.unparse(node.func) not in {"os.fstat"}]
    assert touching == []
