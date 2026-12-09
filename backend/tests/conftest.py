import asyncio
import copy
import importlib
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch
import time

import pytest
import pytest_asyncio
from types import SimpleNamespace
from httpx import ASGITransport, AsyncClient

os.environ.setdefault("OPENROUTER_API_KEY", "test-key")
os.environ.setdefault("CAPABILITY_JOURNAL_SECRET", "test-capability-journal-secret")
# litellm downloads its model cost map from GitHub when it is first imported unless told to use the copy it
# ships. No test may reach the network, so every test process uses the bundled map.
os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "true"


def pytest_configure(config):
    # Process-global state (#1223): every test starts from the same registered
    # module state, and fails if it leaves a task, thread or child process
    # running. Registered as plugins so their autouse fixtures wrap every
    # conftest fixture.
    from tests.support import leaks, state_isolation
    for plugin, name in ((state_isolation, "seraph-state-isolation"), (leaks, "seraph-leak-checks")):
        if not config.pluginmanager.is_registered(plugin):
            config.pluginmanager.register(plugin, name)


def pytest_addoption(parser):
    parser.addoption(
        "--run-real-repo-sandbox",
        action="store_true",
        default=False,
        help="run the explicit rootless Docker repository-repair acceptance journey",
    )


from config.settings import settings
# Register every SQLModel table before any fixture runs ``create_all``.
# ``create_all`` creates only the tables whose models are already imported, so
# without this a table's presence depended on which test imported it first.
# ``test_hermetic_test_inputs`` keeps this list equal to the table owners in src.
TABLE_MODEL_MODULES = ("src.db.models", "src.db.task_method_models")
for _module in TABLE_MODEL_MODULES:
    importlib.import_module(_module)
# Register every capability seam before any test snapshots the registry (#1390).
# A seam registers itself when its module is first imported, and the seam
# registry is restored after every test, so a seam first imported inside one
# test vanished for every later test while its module stayed cached.
# ``test_hermetic_test_inputs`` keeps this list equal to the seam owners in src.
CAPABILITY_SEAM_MODULES = (
    "src.runtime_plugins.browser_seam",
    "src.runtime_plugins.documents",
    "src.runtime_plugins.sandbox_seam",
    "src.runtime_plugins.repository_seam",
    "src.runtime_plugins.external_adapters",
    "src.runtime_plugins.mail_seam",
    "src.runtime_plugins.calendar_seam",
    "src.runtime_plugins.github_seam",
    "src.runtime_plugins.connectors_seam",
)
for _module in CAPABILITY_SEAM_MODULES:
    importlib.import_module(_module)
# Bind the provider clients to the real httpx classes before any fixture replaces them. openai (loaded by
# litellm) subclasses httpx.AsyncClient and httpx.Client at import; first imported under a test's stand-in,
# its default clients would keep that test's transport (or its refusal) for the rest of the process. The
# stand-ins are classes (tests/support/http_clients.py), so this is about which class they bind to, not
# about whether the import works.
HTTP_CLIENT_SUBCLASSING_MODULES = ("litellm", "openai")
for _module in HTTP_CLIENT_SUBCLASSING_MODULES:
    importlib.import_module(_module)
from tests.support.application import serving_app
from src.audit.repository import AuditRepository, audit_repository
from src.llm_runtime import _reset_target_health
from src.memory.flush import _reset_memory_flush_state
from src.memory.snapshots import _reset_bounded_guardian_snapshot_cache
from src.utils.background import drain_tracked_tasks, join_tracked_threads
from tests.support.brokers import fresh_inference_broker  # noqa: F401 - fixture
from tests.support.db import (arm_canonical_engine_sentinel, create_test_database, install_database,
                              note_test_finished, remove_test_database, take_canonical_engine_violations,
                              take_late_canonical_engine_violations)

# ── Settings isolation ──────────────────────────────────

_SETTINGS_SNAPSHOT_KEY = pytest.StashKey[dict]()


def snapshot_settings() -> dict:
    """Return a deep copy of the shared settings object's field values and fields-set."""
    snapshot = copy.deepcopy(settings.__dict__)
    snapshot[_FIELDS_SET_KEY] = set(settings.__pydantic_fields_set__)
    return snapshot


# Not a settings field name, so it never collides with one.
_FIELDS_SET_KEY = "__pydantic_fields_set__"


def restore_settings(snapshot: dict) -> None:
    """Return the shared settings object to ``snapshot``, in place."""
    # The top-level ``__pydantic_fields_set__`` is restored too: boot reads
    # ``settings.model_fields_set`` to find the composition env flags the
    # environment set (``profiles.explicit_env_values``), and an attribute
    # assignment adds to it. Nested models such as ``repo_sandbox`` are
    # restored whole, so their own fields-set comes back.
    snapshot = dict(snapshot)
    fields_set = snapshot.pop(_FIELDS_SET_KEY, None)
    if fields_set is not None:
        object.__setattr__(settings, "__pydantic_fields_set__", set(fields_set))
    current = settings.__dict__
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
    # A connection made between tests came from work the previous test left
    # running; report it instead of clearing it (#1241).
    late = take_late_canonical_engine_violations()
    try:
        return (yield)
    finally:
        try:
            _fail_on_canonical_engine_violations("setup")
        finally:
            # Reported even when setup itself failed: the late connection
            # belongs to the previous test and must not be lost.
            if late:
                pytest.fail(late, pytrace=False)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item, nextitem):
    try:
        return (yield)
    finally:
        # Runs after every fixture finalizer, including ``monkeypatch`` undo, so a
        # direct ``settings.x = ...`` assignment (or an in-place change to a nested
        # settings model) in a test or fixture cannot leak into the next test.
        # This also undoes settings changes made by a module-, class- or
        # session-scoped fixture: such a fixture must set them per test instead.
        snapshot = item.stash.get(_SETTINGS_SNAPSHOT_KEY, None)
        if snapshot is not None:
            # Items live for the whole session; do not keep every test's copy.
            del item.stash[_SETTINGS_SNAPSHOT_KEY]
            restore_settings(snapshot)
        try:
            _fail_on_canonical_engine_violations("teardown")
        finally:
            note_test_finished(item.nodeid)


def pytest_sessionfinish(session, exitstatus):
    # A connection made after the last test's teardown has no next test to
    # fail; fail the run instead (#1241).
    late = take_late_canonical_engine_violations()
    if late:
        reporter = session.config.pluginmanager.get_plugin("terminalreporter")
        if reporter is not None:
            reporter.write_line(late, red=True)
        else:
            sys.stderr.write(late + "\n")
        if session.exitstatus in (pytest.ExitCode.OK, pytest.ExitCode.NO_TESTS_COLLECTED):
            session.exitstatus = pytest.ExitCode.TESTS_FAILED


# ── Database seam (#1222) ───────────────────────────────

# Any connection to the canonical engine fails the test that made it.
arm_canonical_engine_sentinel()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item):
    try:
        return (yield)
    finally:
        _fail_on_canonical_engine_violations("the test body")


def _fail_on_canonical_engine_violations(phase: str) -> None:
    # The refusal may be swallowed by the code under test; the record is not.
    violations = take_canonical_engine_violations()
    if violations:
        pytest.fail(
            f"{len(violations)} connection(s) to the canonical database engine during {phase}; "
            "request the `db` fixture (tests/support/db.py). First attempt:\n" + violations[0],
            pytrace=False,
        )


@pytest.fixture(scope="session")
def _db_template_directory(tmp_path_factory):
    return tmp_path_factory.mktemp("db-template")


@pytest_asyncio.fixture
async def db(tmp_path_factory, _db_template_directory, monkeypatch):
    """The test's own production-configured SQLite file database.

    Installed as the default database, so every ``get_session`` caller uses
    it through the production path. Calling the handle opens a session.
    """
    database = await create_test_database(
        tmp_path_factory.mktemp("db") / "seraph-test.sqlite3",
        template_directory=_db_template_directory,
    )
    install_database(monkeypatch, database.engine)
    try:
        yield database
    finally:
        try:
            await drain_tracked_tasks(timeout_seconds=5.0)
            await asyncio.to_thread(join_tracked_threads, timeout_seconds=5.0)
        finally:
            await database.engine.dispose()
            # About 6 MB per test: a full local run would otherwise keep GBs.
            remove_test_database(database.path)


@pytest.fixture
def async_db(db):
    """Older name for ``db``. Accepts the retired ``indirect=["file"]`` param:
    every test database is now a file database."""
    return db


# ── App / HTTP client fixtures ──────────────────────────

@pytest.fixture
def app():
    return serving_app()


@pytest.fixture(autouse=True)
def isolate_operator_auth_defaults(monkeypatch):
    """Reset per-process auth state and keep catalog refresh off in tests.

    Operator auth settings need no reset here: the root conftest loads no env
    file and pins the auth environment, and the settings restore above undoes
    any per-test change.
    """

    from src.api.auth import _reset_login_throttle_for_tests

    # Each test has its own database and client. Keep the process-local login
    # throttle in the same scope, while preserving throttling within a test.
    _reset_login_throttle_for_tests()
    # No background NEAR catalog reads in tests (#1178); tests drive
    # refresh_catalog_observations directly over intercepted transport.
    monkeypatch.setattr(settings, "near_tee_catalog_refresh_enabled", False)
    yield
    _reset_login_throttle_for_tests()


@pytest.fixture
def catalogue_scheduler_default():
    """Opt a test into the reviewed scheduler row (default on) instead of the test default (#1337)."""


@pytest.fixture(autouse=True)
def test_scheduler_default(request, monkeypatch):
    """The scheduler stays off in tests unless a test turns it on (#1337).

    SCHEDULER_ENABLED is retired, so this replaces the env default the root
    conftest used to set; see ``tests/support/composition.py``.
    """
    from tests.support.composition import set_scheduler_default, use_catalogue_scheduler_default
    if "catalogue_scheduler_default" in request.fixturenames:
        use_catalogue_scheduler_default(monkeypatch)
        yield
        return
    set_scheduler_default(monkeypatch, False)
    explicit_before = "scheduler_enabled" in settings.model_fields_set
    yield
    # The retired value is never read; setting it here would invert boot's check
    # against the test default. Use tests.support.composition.set_scheduler_default.
    assert explicit_before or "scheduler_enabled" not in settings.model_fields_set, (
        "this test assigned settings.scheduler_enabled; SCHEDULER_ENABLED is retired (#1337), "
        "use tests.support.composition.set_scheduler_default instead")


@pytest_asyncio.fixture
async def client(app, async_db, monkeypatch):
    """Async HTTP test client backed by the test's own database (``db``).

    Requested through ``async_db`` so tests that parametrize that name
    indirectly keep resolving it."""
    # The synthetic ASGI host ``test`` is in the default allowed hosts. Pin the
    # allowed origins to the single cockpit origin this fixture's tests use.
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", "http://localhost:3001")
    # #1208: every request passes through the interface gate, with the legacy
    # owners active (the Cordis-owned path has its own tests in
    # test_interface_domains_1208.py). The gate is attached as the lifespan
    # attaches it, from this test's owner rows
    # (an unseeded test database counts as its legacy owners, as at boot) with
    # every bundle selected, so each request passes through its settings, HTTP
    # or WebSocket domain.
    from src.runtime_plugins.bridge import cordis_host
    from src.runtime_plugins.interfaces import interface_gate
    await interface_gate.attach(cordis_host, bundles=None, audit=False)
    # #1209: and through the optional observer/channel adapter gate, legacy owners active.
    from src.runtime_plugins.adapters import adapter_gate
    await adapter_gate.attach(cordis_host, bundles=None, audit=False)
    # #1330: the documents seam is attached the same way, so every document
    # route and launch runs through its (legacy, active) owner.
    from src.runtime_plugins.documents import documents_seam
    await documents_seam.attach(cordis_host, bundles=None, audit=False)
    # #1331: and the MCP external-adapter seam, so MCP routes and calls run through it.
    from src.runtime_plugins.external_adapters import external_adapters_seam
    await external_adapters_seam.attach(cordis_host, bundles=None, audit=False)
    # #1333: and the mail seam, so every mail route and admission runs through its legacy owner.
    from src.runtime_plugins.mail_seam import mail_seam
    await mail_seam.attach(cordis_host, bundles=None, audit=False)
    # #1334: and the calendar seam, so every calendar route and admission runs through its legacy owner.
    from src.runtime_plugins.calendar_seam import calendar_seam
    await calendar_seam.attach(cordis_host, bundles=None, audit=False)
    # #1335: and the GitHub seam, so every GitHub route and admission runs through its legacy owner.
    from src.runtime_plugins.github_seam import github_seam
    await github_seam.attach(cordis_host, bundles=None, audit=False)
    # #1309: and the connector SDK seam (no provider or admission yet).
    from src.runtime_plugins.connectors_seam import connectors_seam
    await connectors_seam.attach(cordis_host, bundles=None, audit=False)
    transport = ASGITransport(app=app)
    try:
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            yield ac
    finally:
        await connectors_seam.detach()
        await github_seam.detach()
        await calendar_seam.detach()
        await mail_seam.detach()
        await external_adapters_seam.detach()
        await documents_seam.detach()
        adapter_gate.detach()
        interface_gate.detach()


@pytest.fixture
def mock_agent():
    agent = MagicMock()
    agent.run.return_value = "Mocked agent response"
    return agent


@pytest.fixture(autouse=True)
def separately_run_plugin_tree(request, monkeypatch):
    """Tests have no managed supervisor, so a host without its own channel runs ``bootstrap.js`` as a separate
    program for each session instead (#1211). A test of the supervisor's channel itself marks itself
    ``supervisor_channel`` and gets the real default (none outside the supervisor)."""
    if request.node.get_closest_marker("supervisor_channel") is None:
        from src.runtime_plugins.tree_channel import SpawnedTree
        monkeypatch.setattr("src.runtime_plugins.bridge.inherited_channel", lambda: SpawnedTree())


@pytest.fixture(autouse=True)
def isolate_inference_broker(fresh_inference_broker):
    """A new remote-inference lane per test (#1223): a lease one test leaves
    held, Unknown or quarantined can never block a later test."""
    return fresh_inference_broker


@pytest.fixture(autouse=True)
def reset_llm_target_health():
    _reset_target_health()
    yield
    _reset_target_health()


@pytest.fixture(autouse=True)
def stub_vlm_runtime_probe():
    async def _probe(*, timeout_seconds: float = 0.75):
        return {
            "checked": False,
            "reachable": False,
            "reason": "test_stub",
            "health": {"checked": False, "ok": False, "status_code": None, "error": ""},
            "backend_health": {"checked": False, "ok": False, "status_code": None, "error": ""},
            "queue_status": {"checked": False, "ok": False, "status_code": None, "error": ""},
            "chat_proxy": {"checked": False, "ok": False, "status_code": None, "error": ""},
        }

    with patch("src.vlm_runtime.probe_effective_vlm_runtime", _probe):
        yield


@pytest.fixture(autouse=True)
def reset_bounded_snapshot_cache():
    _reset_bounded_guardian_snapshot_cache()
    yield
    _reset_bounded_guardian_snapshot_cache()


@pytest.fixture
def real_repo_isolation():
    """Opt a test into the host's real repository OS sandbox (#1065)."""
    from src.execution.repo_isolation import clear_probe_cache
    clear_probe_cache()
    yield
    clear_probe_cache()


@pytest.fixture(autouse=True)
def default_repo_isolation_not_isolated(request, monkeypatch):
    """Repository tests exercise the declared not-isolated path by default.

    Many of them observe host side effects of the repository command (marker
    files, detached processes), which the real sandbox correctly prevents.
    Tests that request ``real_repo_isolation`` use the actual host probe.
    """
    callspec = getattr(request.node, "callspec", None)
    if "real_repo_isolation" in request.fixturenames or (
            callspec is not None and callspec.params.get("repo_isolation") == "real"):
        from src.execution.repo_isolation import clear_probe_cache
        clear_probe_cache()
        return
    from src.execution import repo_isolation

    def not_isolated(runtime, limits, **_kwargs):
        return repo_isolation._not_isolated("bwrap_missing", limits)
    monkeypatch.setattr(repo_isolation, "probe", not_isolated)


@pytest.fixture(autouse=True)
def inference_ledger_shadow_oracle(monkeypatch):
    """#1086: every accounting test also checks bounded verification against
    the pre-#1086 full-ledger decisions, and starts from a fresh process view."""
    from src.workflows import inference_ledger
    inference_ledger.reset_process_state()
    monkeypatch.setattr(inference_ledger, "SHADOW_FULL_LEDGER", True)
    yield
    inference_ledger.reset_process_state()


@pytest.fixture(autouse=True)
def reset_process_singletons(monkeypatch):
    """Give each test the fresh per-process state a real app boot has.

    The observer ``context_manager`` singleton carries operator modes (tool,
    MCP, approval, interruption) and a wall-clock-derived user state; a prior
    test's refresh or mode change otherwise leaks into later tests (e.g. an
    evening refresh makes delivery "quiet", a safe tool mode hides workflow
    tools). The configuration mutation lock is loop-agnostic, but a fresh
    instance keeps a test that leaks it held from blocking later tests.
    """
    from src.model_fabric import effective_policy
    from src.observer.manager import ContextManager, context_manager
    fresh = ContextManager()
    # Reset in place: many modules hold a reference to this exact object.
    context_manager.__dict__.update(fresh.__dict__)
    monkeypatch.setattr(effective_policy, "configuration_mutation_lock", effective_policy.LoopAgnosticLock())
    # Contention backoffs from #702/#1074: a prior test's deferred touch or
    # audited empty poll must not suppress the next test's.
    from src.api import observer as observer_api
    from src.auth import service as auth_service
    monkeypatch.setattr(auth_service, "_auth_touch_retry_after", 0.0)
    monkeypatch.setattr(observer_api, "_empty_poll_audited_at", {})
    # The Vault cipher is cached from the first key it loads; each test has its
    # own workspace and key, so a key cached by a prior test must not decrypt
    # (and fail closed on) this test's Vault.
    from src.vault import crypto as vault_crypto
    monkeypatch.setattr(vault_crypto, "_fernet", None)
    yield


@pytest.fixture(autouse=True)
def reset_memory_flush_cache():
    _reset_memory_flush_state()
    yield
    _reset_memory_flush_state()


def _restore_audit_repository_methods() -> None:
    audit_repository.log_event = AuditRepository.log_event.__get__(
        audit_repository,
        AuditRepository,
    )
    audit_repository.list_events = AuditRepository.list_events.__get__(
        audit_repository,
        AuditRepository,
    )


@pytest.fixture(autouse=True)
def reset_audit_repository_method_patches():
    _restore_audit_repository_methods()
    yield
    _restore_audit_repository_methods()


@pytest.fixture
def openrouter_legacy_reenabled(monkeypatch):
    """Explicit opt-in to the retired OpenRouter route (ADR-035).

    OpenRouter is retired by policy and no production setting can re-enable
    it. Regression tests that pin its historical mechanics (adapters, proofs,
    accounting, reconciliation shapes) request this fixture, or carry the
    ``openrouter_legacy`` marker, with transport still intercepted.
    """
    from src.model_fabric import retirement

    monkeypatch.setattr(retirement, "_OPENROUTER_RETIRED", False)


@pytest.fixture(autouse=True)
def apply_openrouter_legacy_marker(request):
    if request.node.get_closest_marker("openrouter_legacy") is not None:
        request.getfixturevalue("openrouter_legacy_reenabled")


@pytest.fixture(autouse=True)
def ensure_test_workspace_dir():
    Path(os.environ["WORKSPACE_DIR"]).mkdir(parents=True, exist_ok=True)


_HOST_PROCESS_SANDBOX: list = []


@pytest.fixture
def real_process_sandbox_gate():
    """Opt a test out of the host skip below: it asserts the real blocked path (#1103)."""
    yield


@pytest.fixture(autouse=True)
def skip_agent_commands_without_the_process_sandbox(request, monkeypatch):
    """Agent commands always run in the OS sandbox (#1103).

    On a host that cannot provide it (macOS, a container, Linux without bwrap
    or user namespaces), a test that reaches a real launch skips with the
    typed reason (or fails under SERAPH_REQUIRE_REPO_ISOLATION_TESTS=1, which
    CI sets once bwrap works) instead of failing on the product's blocked
    result; argument validation still runs, because it precedes the launch.
    A test that requests ``real_process_sandbox_gate`` sees the product gate.
    """
    if "real_process_sandbox_gate" in request.fixturenames:
        yield
        return
    from src.tools import process_tools

    if not _HOST_PROCESS_SANDBOX:
        try:
            _HOST_PROCESS_SANDBOX.append(process_tools._sandbox_posture())
        except Exception as exc:  # a broken probe must not break unrelated tests
            from src.execution.process_isolation import ProcessIsolationPosture

            _HOST_PROCESS_SANDBOX.append(ProcessIsolationPosture("unavailable", reason=f"probe_error_{type(exc).__name__}"))
    posture = _HOST_PROCESS_SANDBOX[0]
    if posture.isolated:
        yield
        return
    from tests.repo_isolation_support import isolation_unavailable

    original = process_tools._require_sandbox_posture
    original_preflight = process_tools._sandbox_preflight_error

    def skip_on_the_host_posture():
        try:
            current = process_tools._sandbox_posture()
        except Exception:
            current = posture
        if current == posture:
            isolation_unavailable(f"agent process sandbox: {posture.code}")

    def require_or_skip(*args):
        skip_on_the_host_posture()
        return original(*args)

    def preflight_or_skip(*args):
        # The approval wrapper answers the typed block before any approval:
        # a test that reaches it on this host skips the same way.
        skip_on_the_host_posture()
        return original_preflight(*args)

    monkeypatch.setattr(process_tools, "_require_sandbox_posture", require_or_skip)
    monkeypatch.setattr(process_tools, "_sandbox_preflight_error", preflight_or_skip)
    yield


@pytest.fixture
def mocked_canonical_inference_context(monkeypatch):
    """Keep legacy caller tests focused while adoption tests exercise real identity binding."""
    from src.security.trust_contract import canonical_digest

    def context_for_payload(*_args, **kwargs):
        runtime_path = str(_args[0]) if _args else "test_inference"
        return SimpleNamespace(
            request_id="test-inference-request",
            data_digest=canonical_digest(kwargs.get("payload")),
            runtime_path=runtime_path,
            deadline_at=time.time() + float(kwargs.get("timeout_seconds", 300)),
            workload=SimpleNamespace(value="test"),
            egress_class=SimpleNamespace(value="local_only"),
        )
    targets = (
        "src.agent.context_window.build_canonical_inference_context",
        "src.agent.direct_chat.build_canonical_inference_context",
        "src.agent.session.build_canonical_inference_context",
        "src.agent.strategist.build_canonical_inference_context",
        "src.memory.pipeline.extract.build_canonical_inference_context",
        "src.observer.screenshot_semantic_analysis.build_canonical_inference_context",
        "src.scheduler.jobs.activity_digest.build_canonical_inference_context",
        "src.scheduler.jobs.daily_briefing.build_canonical_inference_context",
        "src.scheduler.jobs.end_of_day_goal_report.build_canonical_inference_context",
        "src.scheduler.jobs.evening_review.build_canonical_inference_context",
        "src.scheduler.jobs.screenshot_observation_digest.build_canonical_inference_context",
        "src.scheduler.jobs.weekly_activity_review.build_canonical_inference_context",
    )
    for target in targets:
        monkeypatch.setattr(target, context_for_payload)

    async def completion_transport_stub(**kwargs):
        import asyncio
        import inspect
        import litellm

        result = litellm.completion(
            messages=kwargs["messages"],
            temperature=kwargs["temperature"],
            max_tokens=kwargs["max_tokens"],
        )
        if inspect.isawaitable(result):
            timeout = kwargs.get("timeout")
            result = await asyncio.wait_for(result, timeout=timeout) if timeout is not None else await result
        from src.llm_runtime import _log_llm_runtime_event

        runtime_path = str(kwargs.get("runtime_path") or "test_inference")
        await _log_llm_runtime_event(
            event_type="llm_primary_success",
            summary="Legacy caller fixture completed through the governed boundary",
            details={
                "runtime_path": runtime_path,
                "request_id": "test-inference-request",
                "used_fallback": False,
            },
            request_id="test-inference-request",
        )
        return result

    completion_targets = (
        "src.llm_runtime.completion_with_fallback",
        "src.memory.consolidator.completion_with_fallback",
        "src.agent.strategist.completion_with_fallback",
        "src.scheduler.jobs.activity_digest.completion_with_fallback",
        "src.scheduler.jobs.daily_briefing.completion_with_fallback",
        "src.scheduler.jobs.end_of_day_goal_report.completion_with_fallback",
        "src.scheduler.jobs.evening_review.completion_with_fallback",
        "src.scheduler.jobs.screenshot_observation_digest.completion_with_fallback",
        "src.scheduler.jobs.weekly_activity_review.completion_with_fallback",
    )
    for target in completion_targets:
        monkeypatch.setattr(target, completion_transport_stub)
    return context_for_payload


@pytest.fixture
def mocked_vlm_model_fabric_adoption(monkeypatch, mocked_canonical_inference_context):
    """Let legacy HTTP adapter tests stay transport-focused."""
    async def passthrough(*, context, profile, transport):
        from src.model_fabric.contracts import transport_endpoint

        candidate = SimpleNamespace(endpoint=transport_endpoint(profile))
        return await transport(candidate, False)

    monkeypatch.setattr(
        "src.observer.screenshot_semantic_analysis._run_governed_vlm_adapter",
        passthrough,
    )
    return mocked_canonical_inference_context
