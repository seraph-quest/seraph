"""Python owns one session on the plugin tree's channel, bounded frames and positive cleanup.

This is a lifecycle host, not a policy engine, agent loop, sandbox or second lane. Since #1211 it starts no
process: the managed supervisor runs the plugin tree and hands the worker its channel (``tree_channel``). A boot
is one session on that channel. ``process`` below is that session; its names are kept from the child it replaced.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
import secrets
from typing import Any

from src.utils.clock import get_clock

from .composition import CHILD_ENV, CORDIS_VERSION, CompositionBlocked, ReviewedComposition, reviewed_composition_async, scoped_composition
from .contracts import SERVICE_METHODS, validate_request, validate_result
from .protocol import MAX_PENDING, ProtocolError, encode_frame, read_frame, rpc_deadline
from .tree_channel import TreeChannel, TreeChannelUnavailable, TreeSession, inherited_channel

STDERR_LIMIT = 65_536
# Finite callbacks one original invocation's providers may make. Guardian
# research reads up to four 256 KiB sources in 64 KiB chunks (#1008).
MAX_CALLBACKS = 16
BRANCH_CALLBACKS = {"programme_discovery": 64}


def _callback_budget(native_binding: Any) -> int:
    original = getattr(native_binding, "original", native_binding)
    return BRANCH_CALLBACKS.get(getattr(getattr(original, "binding", None), "native_branch", None), MAX_CALLBACKS)


NODE_REASONS = frozenset({"node_missing", "node_unavailable", "node_unsupported", "node_probe_unresponsive",
                          "node_is_version_manager_shim"})
# The build found an npm other than the exact reviewed pin (the pin itself is never relaxed).
NPM_REASONS = frozenset({"npm_version_mismatch"})
BUILD_REASONS = frozenset({"runtime_package_missing", "runtime_build_stale", "build_receipt_invalid",
                           "runtime_package_invalid_or_missing", "package_pin_mismatch"})


# Docker images build the reviewed package; there the fix is a rebuilt, restarted backend.
DOCKER_RECOVERY = "Under Docker, rebuild and restart the backend with ./manage.sh -e prod up -d --build."


# The build accepts only this npm; a Node that bundles another one cannot build the package.
_NODE_FIX = "install Node 22.12+ or 24.x (24.13.1 bundles the npm 11.8.0 the build needs) and set CORDIS_NODE_PATH to it in {env}"
# Node on PATH is an asdf/mise/nodenv/volta shim: it cannot run in the keyless environment.
_SHIM_FIX = ("node on PATH is a version-manager shim; set CORDIS_NODE_PATH in {env} to the real node (its manager's "
             "which, e.g. `asdf which node`)")
_NPM_FIX = "your Node bundles an npm other than 11.8.0; set CORDIS_NODE_PATH in {env} to Node 24.13.1, which bundles it"
# A build step that outlived its bound on a busy machine; nothing is wrong with the install.
BUSY_REASONS = frozenset({"npm_check_timed_out", "build_timed_out"})
_FIRST_STEP = {"node_is_version_manager_shim": _SHIM_FIX, "npm_version_mismatch": _NPM_FIX}
_NPM_CI = "npm ci --prefix runtime/cordis --ignore-scripts"
# npm looks `node` up on PATH, so CORDIS_NODE_PATH alone does not reach it.
_ON_PATH = "with your Node's directory first on PATH"


def cordis_recovery(state: str, reason: str | None, *, management_only: bool = False) -> str | None:
    """The exact operator fix for a host that is not ready; never a fallback.

    It names the commands of the launcher this backend runs under: the native
    production host (#1138), or the dev stack with the Docker equivalent.
    ``management_only`` (#1210) leaves Docker out: Compose never boots that way.
    A running backend must be stopped first: ``up`` leaves it as it is.
    """
    if state == "ready":
        return None
    native, restart = _restart_commands()
    manage = "./manage.sh -e prod" if native else "./manage.sh -e dev"
    fix = _recovery_steps(state, reason, native=native, manage=manage, restart=restart)
    return fix if native or management_only else f"{fix} {DOCKER_RECOVERY}"


def _restart_commands() -> tuple[bool, str]:
    """Whether this is the native production host, and its stop-then-start commands."""
    from config.settings import settings
    if settings.seraph_host_mode.strip().lower() == "native":
        return True, "./manage.sh -e prod host down and ./manage.sh -e prod host up (or restart your systemd unit)"
    return False, "./manage.sh -e dev local down and ./manage.sh -e dev local up"


def drift_recovery() -> str:
    """The fix for a running build its owner row does not name: a full restart, whose boot records it."""
    native, restart = _restart_commands()
    fix = f"Restart Seraph so boot records the running Cordis build: {restart}."
    return fix if native else f"{fix} {DOCKER_RECOVERY}"


def _recovery_steps(state: str, reason: str | None, *, native: bool, manage: str, restart: str) -> str:
    if reason in NODE_REASONS or reason in NPM_REASONS or reason in BUILD_REASONS or reason == "build_dependencies_missing":
        steps = []
        # A changed pin needs the locked dependencies again: no build installs them.
        install = reason not in BUILD_REASONS or reason == "package_pin_mismatch"
        if reason in NODE_REASONS or reason in NPM_REASONS:
            steps.append(_FIRST_STEP.get(reason, _NODE_FIX).format(env=".env.prod" if native else ".env.dev (or put it first on PATH)"))
        if install and not native:
            steps.append(f"{_ON_PATH} run {_NPM_CI}")
        if native:
            # `host build` refuses while the backend runs.
            text = ", ".join(("stop the backend (./manage.sh -e prod host down, or your systemd unit)", *steps,
                              f"{_ON_PATH} (npm 11.8.0) run {_NPM_CI + ' and ' if install else ''}"
                              "./manage.sh -e prod host build"))
            text += ", then start it again."
        else:
            if reason in BUILD_REASONS:
                # This command reads no env file, so it does not know CORDIS_NODE_PATH.
                steps.append("run ./manage.sh -e dev cordis build (npm 11.8.0; add --node with your CORDIS_NODE_PATH "
                             "if you set one)")
            # Otherwise `local up` builds the package itself, with the configured Node.
            text = ", ".join(steps) + f", then restart with {restart}."
        return text[0].upper() + text[1:]
    if reason in BUSY_REASONS:
        again = ("stop the backend, run ./manage.sh -e prod host build again, then start it" if native
                 else f"restart with {restart}, which builds again")
        return f"The Cordis build did not finish in time; the machine was probably too busy. When it is less busy, {again}."
    if reason == PROVIDER_HANDSHAKE_DEFERRED:
        return ("An in-process maintenance step is running; this runtime starts again through the normal "
                f"start path when the step resumes successfully. If the step failed, restart with {restart}.")
    if state == "cleanup_unknown":
        return f"Reconcile the unknown Cordis cleanup, then restart with {restart}."
    if reason in {PLUGIN_TREE_NOT_STARTED, PLUGIN_START_FAILED}:
        log = "journalctl for your systemd unit" if native else "the backend's log"
        return f"A Cordis plugin did not start; why is in {log}, at the start. Fix that, then restart with {restart}."
    return f"Restart with {restart}; if it stays blocked run {manage} cordis probe."


class HostBlocked(RuntimeError):
    """Only Cordis-dependent work is blocked; current Python core remains usable."""


# A boot that met an in-process maintenance window during its provider handshake (#1344).
PROVIDER_HANDSHAKE_DEFERRED = "provider_handshake_deferred_maintenance"


class ProviderHandshakeDeferred(HostBlocked):
    """The provider worker refused this boot's handshake because a maintenance window
    is (or was, since its reports) open. The boot never admits and its child stops;
    the worker restarts it once, through ``restart_deferred``, when the window ends."""

    def __init__(self) -> None:
        super().__init__(PROVIDER_HANDSHAKE_DEFERRED)


# A boot whose provider reports cannot be produced or acknowledged never admits (#1024).
# A required plugin did not start in the tree (#1211): Cordis is blocked and the worker keeps serving.
PLUGIN_START_FAILED = "required_plugin_start_failed"
# The supervisor's tree ended before it ever answered a hello: it did not start (#1211). Like a plugin that does not
# start, this blocks Cordis and leaves the worker serving management, settings and repair; a restart would fail the
# same way, so it is not a lost session.
PLUGIN_TREE_NOT_STARTED = "plugin_tree_not_started"
_PROVIDER_REPORT_BLOCKS = frozenset({"provider_reports_unavailable", "provider_report_invalid",
                                     "provider_report_not_acknowledged", "provider_activation_unavailable",
                                     PROVIDER_HANDSHAKE_DEFERRED})


@dataclass
class Pending:
    frame: dict[str, Any]
    future: asyncio.Future[dict[str, Any]]
    native_binding: Any = None
    native_callbacks: int = 0
    # The caller was cancelled after the request went out (#1211): the session goes on, the call's native
    # callbacks are still served (their effects are recorded as they happen), and its reply is read and dropped.
    abandoned: bool = False


class CordisHost:
    def __init__(self, *, node_path: Path | None = None, service_dispatch: Any = None, native_services: bool = False,
                 package_root: Path | None = None, channel: TreeChannel | None = None):
        # Only the fixed native owner may resolve/dispatch canonical invocations.
        self.service_dispatch = service_dispatch
        self._native_services = native_services
        self._native_inflight: set[str] = set()
        self.node_path = node_path
        # A separately reviewed package copy (e.g. an alternative profile); None is the checked-in package.
        self.package_root = package_root
        # Where the plugin tree is (#1211): None is the managed supervisor's channel, when there is one.
        self.channel = channel
        self.state = "stopped"
        self.reason: str | None = "not_started"
        self.reviewed: ReviewedComposition | None = None
        self.process: TreeSession | None = None
        self.boot_nonce: str | None = None
        self._out_seq = 0
        self._in_seq = 0
        self._pending: dict[str, Pending] = {}
        self._unresolved = 0
        self._tasks: dict[str, asyncio.Task[Any] | None] = {}
        self._cleanup_task: asyncio.Task[None] | None = None
        self._lifecycle_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._reaped = False
        self._cleanup_state = "not_started"
        self._cordis_disposal = "not_started"
        self._plugins: list[dict[str, Any]] = []
        self._readiness_checked_at: int | None = None
        self.stderr_bytes = 0
        # Host-reported provider readiness the child acknowledged (#1024), and
        # the host's source of fresh reports, sent after every (re)start.
        self._provider_reports: dict[str, dict[str, Any]] = {}
        self.provider_reports_source: Any = None
        # The worker's facade activation step (#1024): called with this host after
        # the reports, before admission, so a Cordis-owned facade domain's
        # provider activates only on this boot's facade answer.
        self.facade_activation_source: Any = None
        # Facade domains this boot activated: deactivated (best effort) at stop.
        self._facade_activations: dict[str, dict[str, Any]] = {}
        # (reports source set, activation source set) for the current boot (#1344).
        self._boot_sources: tuple[bool, bool] = (False, False)
        # #1211: this session answered its hello, and was admitted. Only an answered session can be ended with
        # the orderly shutdown; losing an admitted one on the supervisor's channel ends the worker.
        self._hello_answered = False
        self._session_admitted = False
        # Called once with the fence reason when an admitted session on the supervisor's channel is lost
        # (managed_serving sets it to the worker's typed stop).
        self.on_session_lost: Any = None
        # Whether the tree on this host's channel ever answered a hello (#1211): losing a tree that did is a lost
        # tree; losing one that never did is a tree that did not start, which stays so for this worker.
        self._tree_served = False
        self._tree_not_started = False

    @property
    def admitting(self) -> bool:
        return self.state == "ready" and self.process is not None and self.process.returncode is None and self._cleanup_state == "pending"

    def snapshot(self) -> dict[str, Any]:
        """Cached diagnostics cannot establish current child readiness."""
        return self._snapshot(verified=False)

    def _snapshot(self, *, verified: bool) -> dict[str, Any]:
        active_tasks = sum(task is None or not task.done() for task in self._tasks.values())
        resources = active_tasks + (1 if self.process is not None and not self._reaped else 0)
        state, reason = self.state, self.reason
        if state == "ready" and not self.admitting:
            state, reason = "blocked", reason or "child_unavailable"
        readiness = "verified" if verified and self.admitting else "unknown"
        if state == "ready" and not verified:
            state, reason = "blocked", "readiness_not_checked"
        elif state in {"blocked", "cleanup_unknown"}:
            readiness = "blocked"
        return {
            "runtime_role": "lifecycle_host", "state": state, "reason": reason,
            "recovery": cordis_recovery(state, reason),
            "readiness": {"state": readiness, "checked_at": self._readiness_checked_at},
            "native_services": self._native_service_snapshot(),
            "profile_id": self.reviewed.profile["profile_id"] if self.reviewed else None,
            "cordis_version": CORDIS_VERSION,
            "node_version": self.reviewed.node_version if self.reviewed else None,
            "composition_digest": self.reviewed.composition_digest if self.reviewed else None,
            "package_digest": self.reviewed.package_digest if self.reviewed else None,
            "plugins": [{**plugin, "state": "blocked", "reason": reason} if state == "blocked" else dict(plugin) for plugin in self._plugins],
            "cleanup": {"state": self._cleanup_state, "process_reaped": self._reaped,
                        "resources_remaining": resources if self._cleanup_state != "unknown" else None,
                        "cordis_disposal": self._cordis_disposal},
        }

    def _native_service_snapshot(self) -> dict[str, Any]:
        """Fixed inventory: blocked methods are visible, never silently successful."""
        supported = sorted(getattr(self.service_dispatch, "supported_methods", ()))
        if self.service_dispatch is None and self._native_services:
            from .dispatch import SUPPORTED_METHODS
            supported = sorted(SUPPORTED_METHODS)
        return {"state": "partial" if supported and self.admitting else "blocked",
                "supported_methods": supported,
                "blocked_methods": sorted(SERVICE_METHODS - set(supported)),
                # Typed per-call storage contention; these never fence the boot.
                "transient_failures": getattr(self.service_dispatch, "transient_failures", 0),
                "last_transient_reason": getattr(self.service_dispatch, "last_transient_reason", None)}

    def decline(self, reason: str | None) -> None:
        """Report why a management-only boot (#1210) never starts the child; ``None`` ends that boot."""
        if self.process is not None and not self._reaped:
            raise HostBlocked("resource ownership conflict")
        self.state, self.reason = ("stopped", "not_started") if reason is None else ("blocked", reason)

    def _task(self, name: str, coroutine: Any) -> asyncio.Task[Any]:
        if name in self._tasks:
            coroutine.close()
            raise HostBlocked("resource ownership conflict")
        self._tasks[name] = None  # Reserve before the task can start.
        task = asyncio.create_task(coroutine, name=f"cordis-owned-{name}")
        self._tasks[name] = task
        return task

    def _tree_channel_lost(self) -> None:
        """The supervisor's tree ended its end of the channel, whether a session was open or not (#1211). A tree
        that ever answered a hello is lost: nothing can start it again while this worker runs, so the worker stops
        (77) and the supervisor restarts both. One that never answered did not start; the session that was waiting
        for its hello ends blocked (``_stop_owned``) and the worker keeps serving."""
        if self._tree_served and self.on_session_lost is not None:
            self.on_session_lost("plugin_tree_channel_closed")

    def _fence(self, reason: str) -> None:
        lost = self._session_admitted and getattr(self.process, "orderly_only", False) is True
        self._session_admitted = False
        if lost and self.on_session_lost is not None:
            # Nothing on this channel can be restarted provably while the worker runs: the worker stops.
            self.on_session_lost(reason)
        self.state, self.reason = "blocked", reason
        for request_id, pending in list(self._pending.items()):
            if not pending.future.done():
                pending.future.set_exception(HostBlocked(reason))
            if pending.abandoned:
                # Nobody awaits it: lost before its reply, its outcome is the session's (cleanup_unknown).
                pending.future.exception()
                self._pending.pop(request_id, None)
                self._release_abandoned_key(pending)
        if self.process is not None and (self._cleanup_task is None or self._cleanup_task.done()):
            self._tasks.pop("cleanup", None)
            self._cleanup_task = self._task("cleanup", self.stop(preserve_blocked=True))

    async def start(self) -> bool:
        if self._cleanup_task is not None and not self._cleanup_task.done():
            await asyncio.shield(self._cleanup_task)
        async with self._lifecycle_lock:
            return await self._start_locked()

    async def restart_deferred(self, boot_nonce: str | None, *, may_start: Any = None) -> bool:
        """Start again through the normal start path, only for the boot the worker deferred (#1344).

        Keyed to identity, never to time: the host must still be the blocked boot
        whose provider handshake met the maintenance window (same boot nonce, same
        typed reason). A host that was stopped, restarted, fenced or left with
        unknown cleanup since is not touched. Under the lifecycle lock (so a
        teardown that ran while this waited is seen), the provider sources the
        deferred boot had must still be set and ``may_start`` (the owner's own
        predicate, e.g. "not shutting down") must still hold: a restart never
        becomes a boot that admits without its reports and facade answers.
        """
        if self._cleanup_task is not None and not self._cleanup_task.done():
            await asyncio.shield(self._cleanup_task)
        async with self._lifecycle_lock:
            if (boot_nonce is None or self.boot_nonce != boot_nonce or self.state != "blocked"
                    or self.reason != PROVIDER_HANDSHAKE_DEFERRED or self._cleanup_state != "clean"):
                return False
            if self._boot_sources != (self.provider_reports_source is not None,
                                      self.facade_activation_source is not None):
                return False
            if may_start is not None and not may_start():
                return False
            return await self._start_locked()

    async def _start_locked(self) -> bool:
        if self.admitting:
            return True
        if self._tree_not_started:
            self.state, self.reason = "blocked", PLUGIN_TREE_NOT_STARTED
            return False
        if self._cleanup_state == "unknown":
            self.state, self.reason = "cleanup_unknown", "owned_cleanup_unknown"
            return False
        if self.process is not None and not self._reaped:
            await self._stop_owned(preserve_blocked=False)
            if self._cleanup_state != "clean":
                return False
        try:
            # #1424: awaited, so the loop keeps serving while ``node --version`` runs.
            self.reviewed = (await reviewed_composition_async(node_path=self.node_path)
                             if self.package_root is None else
                             await reviewed_composition_async(node_path=self.node_path, root=self.package_root))
        except CompositionBlocked as exc:
            self.state, self.reason = "blocked", exc.reason
            self._plugins = []
            return False
        # #1210: the child composes only what the booted profile selects (headless drops the cockpit and edge).
        from .profiles import booted_profile
        booted = booted_profile()
        self.reviewed = scoped_composition(self.reviewed, None if booted is None else booted.profile.bundles)
        channel = self.channel if self.channel is not None else inherited_channel()
        if channel is None:
            # Not under the managed supervisor (#1211): there is no tree, and this host never starts one.
            self.state, self.reason = "blocked", "cordis_channel_unavailable"
            self._plugins = []
            return False
        if self._native_services and self.service_dispatch is None:
            # Construction has no DB/contact side effects. Resolve the fixed
            # owner only after the reviewed package preflight.
            from .dispatch import NativeServiceDispatcher
            self.service_dispatch = NativeServiceDispatcher()
        # Read once per boot: a source cleared mid-start (shutdown) never turns this
        # boot into one that admits without its reports and facade answers.
        reports_source, activation_source = self.provider_reports_source, self.facade_activation_source
        # Which sources this boot ran with: a deferred restart needs the same ones (#1344).
        self._boot_sources = (reports_source is not None, activation_source is not None)
        self.state, self.reason = "starting", None
        self._hello_answered = self._session_admitted = False
        self.boot_nonce = secrets.token_hex(32)
        self._provider_reports = {}
        self._facade_activations = {}
        self._readiness_checked_at = None
        self._in_seq = self._out_seq = 0
        self._pending.clear()
        self._tasks.clear()
        self._cleanup_state, self._cordis_disposal = "pending", "not_started"
        self._reaped, self.stderr_bytes = False, 0
        self.process = None
        # Reserve session ownership before the session opens. Shield the opening
        # so cancellation cannot lose the returned session handle.
        spawn = self._task("spawn", channel.open_session(self.reviewed.child_argv, cwd=str(self.reviewed.root),
                                                         env=dict(CHILD_ENV)))
        try:
            self.process = await asyncio.shield(spawn)
            if hasattr(channel, "on_lost"):
                channel.on_lost = self._tree_channel_lost
            # The loop that owns the child's pipes; other loops must hop onto it (#1020).
            self.owner_loop = asyncio.get_running_loop()
            self._task("stdout", self._read_loop())
            if self.process.stderr is not None:
                # Only a separately run tree has its own stderr; the supervisor's tree logs to the supervisor's.
                self._task("stderr", self._stderr_loop())
            response = await self._rpc("bootstrap.hello", internal=True)
            self._hello_answered = self._tree_served = True
            if response["payload"]["state"] == "blocked":
                # A plugin did not start (#1211): a blocked boot whose session still ends in order, so the worker
                # keeps serving management, settings and repair instead of restarting in a loop.
                self._plugins = []
                raise HostBlocked(PLUGIN_START_FAILED)
            self._plugins = response["payload"]["plugins"]
            self._verify_plugins(self._plugins)
            if reports_source is not None:
                # Every boot's facades learn what Python currently hosts
                # before the host admits anything (#1024); a source or
                # report failure blocks this boot and stops the child. The
                # source is given this host so a handshake that meets a
                # maintenance window is deferred for this boot (#1344).
                try:
                    reports = await reports_source(self)
                except (asyncio.CancelledError, ProviderHandshakeDeferred):
                    raise
                except Exception as exc:  # noqa: BLE001 - typed block, child stopped below
                    raise HostBlocked("provider_reports_unavailable") from exc
                from .protocol import validate_provider_report
                try:
                    reports = [validate_provider_report(dict(report), "provider.readiness") for report in reports]
                except (ProtocolError, TypeError, ValueError) as exc:
                    raise HostBlocked("provider_report_invalid") from exc
                await self._send_provider_reports(reports)
            if activation_source is not None:
                try:
                    await activation_source(self)
                except (asyncio.CancelledError, ProviderHandshakeDeferred):
                    raise
                except ProtocolError:
                    raise
                except Exception as exc:  # noqa: BLE001 - typed block, child stopped below
                    raise HostBlocked("provider_activation_unavailable") from exc
            self.state, self.reason = "ready", None
            self._session_admitted = True
            return True
        except asyncio.CancelledError:
            self.process = await spawn
            self.state, self.reason = "blocked", "startup_cancelled"
            await self._stop_owned(preserve_blocked=True)
            raise
        except HostBlocked as exc:
            self.state, self.reason = "blocked", self.reason or (
                exc.args[0] if exc.args and (exc.args[0] in _PROVIDER_REPORT_BLOCKS or exc.args[0] == PLUGIN_START_FAILED)
                else "child_failed")
            await self._stop_owned(preserve_blocked=True)
            return False
        except TreeChannelUnavailable as exc:
            self.state, self.reason = "blocked", str(exc) or "cordis_channel_unavailable"
            await self._stop_owned(preserve_blocked=True)
            channel = self.channel if self.channel is not None else inherited_channel()
            if getattr(channel, "closed", False) and self.on_session_lost is not None:
                # The supervisor's channel is gone for good (#1211): the worker stops, as for a lost session.
                self.on_session_lost("plugin_tree_channel_closed")
            return False
        except (OSError, ProtocolError, asyncio.TimeoutError):
            self.state, self.reason = "blocked", self.reason or "child_failed"
            await self._stop_owned(preserve_blocked=True)
            return False

    def _verify_plugins(self, plugins: list[dict[str, Any]]) -> None:
        assert self.reviewed is not None
        specs = {spec["id"]: spec for spec in self.reviewed.profile["plugins"]}
        digests = self.reviewed.plugin_digests or {}
        if ({plugin["id"] for plugin in plugins} != set(specs) or len(plugins) != len(specs)
                or any(plugin["digest"] != digests.get(plugin["id"]) for plugin in plugins)
                or any(specs[plugin["id"]]["required"] and plugin["state"] != "ready" for plugin in plugins)):
            raise ProtocolError("required plugin unavailable or provider digest changed")

    async def _read_loop(self) -> None:
        assert self.process is not None and self.process.stdout is not None
        try:
            while True:
                frame = await read_frame(self.process.stdout)
                if (frame["boot_nonce"] != self.boot_nonce or frame["seq"] != self._in_seq + 1
                        or self.reviewed is None or frame["composition_digest"] != self.reviewed.composition_digest
                        or frame["package_digest"] != self.reviewed.package_digest):
                    raise ProtocolError("boot, package or sequence mismatch")
                if frame["kind"] == "request":
                    # A child request is only a callback inside one pending
                    # original native invocation; its method is gated by that
                    # invocation's reviewed closure in the dispatcher.
                    if (frame["method"] not in SERVICE_METHODS or self.service_dispatch is None
                            or not self.admitting or frame["request_id"] != f"c-{frame['seq']}"
                            or self._unresolved >= MAX_PENDING
                            or frame["deadline_at"] <= int(get_clock().time() * 1000)):
                        raise ProtocolError("unadmitted native service request")
                    originals = [entry for entry in self._pending.values()
                                 if entry.native_binding is not None and not entry.future.done()
                                 and entry.native_callbacks < _callback_budget(entry.native_binding)
                                 and all(entry.frame[key] == frame[key] for key in (
                                     "invocation_ref", "composition_epoch", "deadline_at",
                                     "boot_nonce", "package_digest", "composition_digest"))]
                    if len(originals) != 1:
                        raise ProtocolError("native request lacks unique original scoped invocation")
                    originals[0].native_callbacks += 1
                    self._in_seq = frame["seq"]
                    self._unresolved += 1
                    name = f"service-{frame['seq']}"
                    self._task(name, self._serve_native(frame, name, originals[0].native_binding))
                    continue
                pending = self._pending.get(frame["request_id"])
                if pending is None or pending.future.done():
                    raise ProtocolError("unsolicited or duplicate response")
                request = pending.frame
                expected = "runtime.ready" if request["method"] == "bootstrap.hello" else request["method"]
                if frame["method"] != expected or any(frame[key] != request[key] for key in ("invocation_ref", "composition_epoch", "composition_digest", "package_digest", "deadline_at")) or frame["deadline_at"] <= int(get_clock().time() * 1000):
                    raise ProtocolError("response identity or deadline mismatch")
                if frame["method"] == "runtime.status" or (frame["method"] == "runtime.ready"
                                                           and frame["payload"]["state"] == "ready"):
                    self._verify_plugins(frame["payload"]["plugins"])
                self._in_seq = frame["seq"]
                pending.future.set_result(frame)
                if pending.abandoned:
                    self._pending.pop(frame["request_id"], None)
                    self._release_abandoned_key(pending)
        except asyncio.CancelledError:
            raise
        except (ProtocolError, HostBlocked, OSError, ValueError, TypeError, KeyError):
            if self.state not in {"quiescing", "stopped", "cleanup_unknown"}:
                self._fence("protocol_rejected_or_pipe_lost")

    async def _serve_native(self, request: dict[str, Any], name: str, called_scope: Any) -> None:
        """One bounded native dispatch/result; a lost ACK never renews the job."""
        original_boot = self.boot_nonce
        try:
            from .dispatch import CalledServiceInvocation
            pending = self._pending.get(getattr(called_scope, "parent_request_id", None))
            if (type(called_scope) is not CalledServiceInvocation or pending is None
                    or pending.future.done() or pending.native_binding is not called_scope
                    or called_scope.host_boot_nonce != original_boot):
                raise ProtocolError("native parent correlation no longer active")
            remaining = max(0, (request["deadline_at"] - int(get_clock().time() * 1000)) / 1000)
            async with get_clock().timeout(remaining):
                payload = await self.service_dispatch.dispatch(request, called_scope=called_scope)
                validate_result(request["method"], payload)
                async with self._write_lock:
                    if (self.boot_nonce != original_boot or not self.admitting
                            or int(get_clock().time() * 1000) >= request["deadline_at"]
                            or self.process is None or self.process.stdin is None):
                        raise ProtocolError("native result lost original boot/deadline")
                    response = {**request, "kind": "response", "seq": self._out_seq + 1, "payload": payload}
                    wire = encode_frame(response)
                    self._out_seq = response["seq"]
                    self.process.stdin.write(wire)
                    await self.process.stdin.drain()
        except asyncio.CancelledError:
            raise
        except Exception:
            # No native exception message/private payload enters a child/log.
            self._fence("native_service_failed_or_ack_lost")
        finally:
            self._unresolved -= 1
            self._tasks.pop(name, None)

    async def request_service(self, method: str, payload: dict[str, Any], *, original_scope: Any) -> dict[str, Any]:
        """Forward only an already captured original native invocation scope."""
        from .dispatch import OriginalServiceInvocation
        from .ownership import RuntimeCompositionBinding
        validate_request(method, payload)
        if self.service_dispatch is None or not self.admitting:
            raise HostBlocked("native_services_unavailable")
        if (type(original_scope) is not OriginalServiceInvocation
                or type(original_scope.binding) is not RuntimeCompositionBinding
                or not original_scope.binding.allows(method)):
            raise HostBlocked("native_original_scope_missing_or_method_changed")
        if (original_scope.host_boot_nonce != self.boot_nonce or self.reviewed is None
                or original_scope.witness["package_digest"] != self.reviewed.package_digest
                or original_scope.witness["host_composition_digest"] != self.reviewed.composition_digest):
            raise HostBlocked("native_original_host_changed")
        key = original_scope.witness["invocation_ref"]
        if key in self._native_inflight:
            raise HostBlocked("native_original_scope_already_pending")
        # A bare locator never fetches a later claim/fence or renews an old call.
        self._native_inflight.add(key)
        try:
            response = await self._rpc(method, invocation_ref=key, deadline_at=original_scope.deadline_at,
                                       composition_epoch=original_scope.binding.epoch_for(method),
                                       payload=payload, native_binding=original_scope)
            return validate_result(method, response["payload"])
        finally:
            if not any(entry.abandoned and entry.frame["invocation_ref"] == key for entry in self._pending.values()):
                self._native_inflight.discard(key)

    async def _stderr_loop(self) -> None:
        assert self.process is not None and self.process.stderr is not None
        try:
            while data := await self.process.stderr.read(4096):
                self.stderr_bytes += len(data)
                if self.stderr_bytes > STDERR_LIMIT:
                    self._fence("stderr_limit_exceeded")
                    return
        except asyncio.CancelledError:
            raise
        except OSError:
            self._fence("stderr_pipe_lost")

    async def request(self, method: str = "runtime.status", *, invocation_ref: str | None = None,
                      deadline_at: int | None = None) -> dict[str, Any]:
        if not self.admitting:
            raise HostBlocked(self.reason or "runtime_not_ready")
        if method not in {"runtime.status", "invocation.cancel"}:
            raise HostBlocked("control_not_public")
        return (await self._rpc(method, invocation_ref=invocation_ref, deadline_at=deadline_at))["payload"]

    async def report_providers(self, reports: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Report Python-hosted provider readiness to the child's facades.

        Frames flow host to child only and carry the closed five-field report;
        the child never initiates one and nothing it answers can activate or
        deactivate a provider.
        """
        if not self.admitting:
            raise HostBlocked(self.reason or "runtime_not_ready")
        return await self._send_provider_reports(reports)

    async def _send_provider_reports(self, reports: list[dict[str, Any]]) -> list[dict[str, Any]]:
        from .protocol import validate_provider_report
        acknowledged = []
        for report in reports:
            report = validate_provider_report(dict(report), "provider.readiness")
            response = await self._rpc("provider.readiness", internal=True, payload=report)
            if response["payload"] != {"domain": report["domain"], "state": "recorded"}:
                raise HostBlocked("provider_report_not_acknowledged")
            self._provider_reports[report["domain"]] = report
            acknowledged.append(response["payload"])
        return acknowledged

    async def activate_facade(self, request: dict[str, Any]) -> dict[str, Any]:
        """Ask this boot's facade whether it activates at the Cordis owner's epoch (#1024).

        Host to child only; the closed request names a non-pinned facade
        domain, its Cordis owner epoch and digest, and nothing else. The answer
        is validated and returned; the caller (the provider worker) decides.
        """
        from .protocol import validate_facade_request, validate_facade_response
        if self.state not in {"starting", "ready"} or self.process is None:
            raise HostBlocked(self.reason or "runtime_not_ready")
        request = validate_facade_request(dict(request), "provider.activate")
        response = await self._rpc("provider.activate", internal=True, payload=request)
        result = validate_facade_response(response["payload"], "provider.activate")
        if result["domain"] != request["domain"] or result["epoch"] != request["epoch"]:
            raise ProtocolError("facade answer does not match its request")
        if result["state"] == "activated":
            self._facade_activations[request["domain"]] = {"epoch": request["epoch"]}
        else:
            self._facade_activations.pop(request["domain"], None)
        return result

    async def deactivate_facade(self, domain: str, epoch: int, reason_code: str) -> None:
        """Tell this boot's facade it no longer forwards; best effort, never blocks a stop."""
        from .protocol import validate_facade_request, validate_facade_response
        self._facade_activations.pop(domain, None)
        if self.state not in {"starting", "ready", "quiescing"} or self.process is None:
            return
        request = validate_facade_request({"domain": domain, "epoch": epoch, "reason_code": reason_code},
                                          "provider.deactivate")
        response = await self._rpc("provider.deactivate", internal=True, payload=request)
        validate_facade_response(response["payload"], "provider.deactivate")

    async def refresh_status(self, *, deadline_at: int | None = None) -> dict[str, Any]:
        """One current-boot readback, bounded below the browser's five seconds.

        The caller's original deadline also bounds writer admission and response;
        historical plugin details and timestamps never imply live readiness.
        """
        if not self.admitting:
            return self.snapshot()
        now = int(get_clock().time() * 1000)
        if deadline_at is not None and type(deadline_at) is not int:
            return self.snapshot()
        deadline = min(now + 4000, deadline_at if deadline_at is not None else now + 4000)
        original_boot = self.boot_nonce
        try:
            payload = await self.request(deadline_at=deadline)
        except (HostBlocked, ProtocolError):
            return self.snapshot()
        if original_boot != self.boot_nonce or not self.admitting or int(get_clock().time() * 1000) >= deadline:
            return self.snapshot()
        if payload["state"] != "ready":
            self._fence("runtime_not_ready")
            return self.snapshot()
        self._plugins = payload["plugins"]
        self._readiness_checked_at = int(get_clock().time() * 1000)
        return self._snapshot(verified=True)

    async def _rpc(self, method: str, *, internal: bool = False, invocation_ref: str | None = None,
                   deadline_at: int | None = None, composition_epoch: int | None = None,
                   payload: dict[str, Any] | None = None, native_binding: Any = None) -> dict[str, Any]:
        if not internal and not self.admitting:
            raise HostBlocked("runtime_not_ready")
        if self.process is None or self.process.stdin is None or self.reviewed is None or self.boot_nonce is None:
            raise HostBlocked("runtime_not_started")
        if self._unresolved >= MAX_PENDING:
            raise HostBlocked("rpc_capacity_exhausted")
        now = int(get_clock().time() * 1000)
        if deadline_at is not None and (type(deadline_at) is not int or deadline_at <= now):
            raise HostBlocked("deadline_expired")
        if method in SERVICE_METHODS:
            from .dispatch import OriginalServiceInvocation
            if type(native_binding) is not OriginalServiceInvocation or deadline_at != native_binding.deadline_at:
                raise HostBlocked("native_original_deadline_scope_required")
        elif native_binding is not None:
            raise HostBlocked("native_binding_unexpected")
        try:
            deadline = rpc_deadline(method, now=now, original_deadline=deadline_at)
        except ProtocolError as error:
            raise HostBlocked(str(error)) from error
        original_boot = self.boot_nonce
        self._unresolved += 1
        future = asyncio.get_running_loop().create_future()
        request_id: str | None = None
        locked = False
        try:
            await get_clock().wait_for(self._write_lock.acquire(), max(0.001, (deadline - int(get_clock().time() * 1000)) / 1000))
            locked = True
            if self.boot_nonce != original_boot or (not internal and not self.admitting):
                raise HostBlocked("boot_changed_or_admission_closed")
            if len(self._pending) >= MAX_PENDING:
                raise HostBlocked("rpc_capacity_exhausted")
            if deadline <= int(get_clock().time() * 1000):
                raise HostBlocked("deadline_expired")
            seq = self._out_seq + 1
            request_id = f"r-{seq}"
            frame = {"protocol": 1, "boot_nonce": self.boot_nonce, "request_id": request_id, "seq": seq,
                     "kind": "request", "method": method, "invocation_ref": invocation_ref,
                     "composition_epoch": composition_epoch, "composition_digest": self.reviewed.composition_digest,
                     "package_digest": self.reviewed.package_digest, "deadline_at": deadline,
                     "payload": payload if payload is not None else {}}
            wire = encode_frame(frame)  # Validate before consuming a sequence.
            self._out_seq = seq
            called = None
            if native_binding is not None:
                from .dispatch import CalledServiceInvocation
                called = CalledServiceInvocation(native_binding, method, composition_epoch,
                                                 deadline, request_id, original_boot)
            self._pending[request_id] = Pending(frame, future, called)
            self.process.stdin.write(wire)
            await get_clock().wait_for(self.process.stdin.drain(), max(0.001, (deadline - int(get_clock().time() * 1000)) / 1000))
            self._write_lock.release()
            locked = False
            # Shielded: a cancelled caller leaves the request to the session instead of cancelling it.
            return await get_clock().wait_for(asyncio.shield(future),
                                              max(0.001, (deadline - int(get_clock().time() * 1000)) / 1000))
        except asyncio.CancelledError:
            pending = self._pending.get(request_id) if request_id is not None else None
            # A reply that already arrived leaves nothing open: no fence, nothing to wait for.
            if pending is not None and not future.done():
                if internal:
                    self._fence("rpc_cancelled")
                else:
                    # A caller that went away (a closed WebSocket, a cancelled turn) is not a broken session: the
                    # request is already on the channel, so its reply is read and dropped (#1211). The call's own
                    # deadline still holds.
                    pending.abandoned = True
                    self._task(f"abandoned-{request_id}", self._watch_abandoned(request_id, pending))
            raise
        except (OSError, ConnectionError, asyncio.TimeoutError) as exc:
            if request_id in self._pending:
                self._fence("rpc_failed_or_deadline_expired")
            raise HostBlocked(self.reason or "rpc_deadline_expired") from exc
        finally:
            if locked:
                self._write_lock.release()
            self._unresolved -= 1
            abandoned = request_id is not None and getattr(self._pending.get(request_id), "abandoned", False)
            if request_id is not None and not abandoned:
                self._pending.pop(request_id, None)
            if future.done() and not future.cancelled():
                future.exception()  # Retrieve fenced write failures even before awaiting.
            elif not future.done() and not abandoned:
                future.cancel()

    async def _watch_abandoned(self, request_id: str, pending: Pending) -> None:
        """The deadline of a call whose caller went away: past it with no reply, the session fences as for any call."""
        name = f"abandoned-{request_id}"
        try:
            remaining = (pending.frame["deadline_at"] - int(get_clock().time() * 1000)) / 1000
            await get_clock().wait_for(asyncio.shield(pending.future), max(0.001, remaining))
        except asyncio.TimeoutError:
            # Still unanswered and still this call's; a stop under way settles it itself (as the reader does).
            if self._pending.get(request_id) is pending and self.state not in {"quiescing", "stopped", "cleanup_unknown"}:
                self._fence("rpc_failed_or_deadline_expired")
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a fenced or stopped session already settled this call
            pass
        finally:
            # The reply, the fence or the stop that removed the entry released its invocation; only that one may.
            self._tasks.pop(name, None)

    def _release_abandoned_key(self, pending: Pending) -> None:
        """An abandoned service call holds its invocation until it is settled (no second original may run)."""
        if pending.native_binding is not None:
            self._native_inflight.discard(pending.frame["invocation_ref"])

    async def stop(self, *, preserve_blocked: bool = False) -> None:
        try:
            cleanup = self._cleanup_task
            if cleanup is not None and cleanup is not asyncio.current_task() and not cleanup.done():
                await asyncio.shield(cleanup)
            async with self._lifecycle_lock:
                await self._stop_owned(preserve_blocked=preserve_blocked)
            cleanup = self._cleanup_task
            if cleanup is not None and cleanup is not asyncio.current_task() and not cleanup.done():
                await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            # Caller cancellation must not orphan the owned child/reap obligation.
            if asyncio.current_task() is not self._cleanup_task:
                self._fence("shutdown_cancelled")
            raise

    async def _stop_owned(self, *, preserve_blocked: bool) -> None:
        # A stop the host asked for is not a lost session (#1211).
        self._session_admitted = False
        previous_reason = self.reason
        process = self.process
        # Whether the tree's end had gone before this stop closes the worker's own.
        # Only a session on the supervisor's channel can say so; anything else (a separately run tree) never did.
        channel_ended = getattr(process, "channel_ended", False) is True
        if process is None:
            if self._cleanup_state == "pending":
                self._cleanup_state = "clean"
            if not preserve_blocked:
                self.state, self.reason = "stopped", None
            return
        if self._reaped:
            if not preserve_blocked and self._cleanup_state == "clean":
                self.state, self.reason = "stopped", None
            return
        # Admission closes before any drain/restart. No original RPC gets renewed.
        self.state = "quiescing"
        shutdown_disposal_proof = None
        original_boot = self.boot_nonce
        now = int(get_clock().time() * 1000)
        drain_deadline = min([now + 10_000, *[pending.frame["deadline_at"] for pending in self._pending.values()]])
        # A session on the supervisor's channel cannot be ended any other provable way (#1211): while its frames
        # are still in step, even a blocked boot (a deferred handshake, #1344) ends it with the orderly shutdown.
        reader = self._tasks.get("stdout")
        orderly = (not preserve_blocked or (getattr(process, "orderly_only", False) is True and self._hello_answered
                                            and reader is not None and not reader.done()))
        if process.returncode is None and orderly:
            try:
                abandoned = [entry.future for entry in self._pending.values() if entry.abandoned]
                if abandoned:
                    # Calls whose callers went away may still be running in the tree, and a shutdown with a call
                    # in flight cannot be confirmed: let them answer, within the drain deadline.
                    await get_clock().wait_for(asyncio.wait(abandoned),
                                               max(0.001, (drain_deadline - int(get_clock().time() * 1000)) / 1000))
                for domain, activation in list(self._facade_activations.items()):
                    # Best effort: the facade stops forwarding before the child quiesces.
                    try:
                        request = {"domain": domain, "epoch": activation["epoch"], "reason_code": "host_stopping"}
                        await self._rpc("provider.deactivate", internal=True, deadline_at=drain_deadline,
                                        payload=request)
                    except (HostBlocked, ProtocolError):
                        break
                self._facade_activations.clear()
                for report in list(self._provider_reports.values()):
                    # Best effort: the facades report quiescing; providers stay
                    # Python-owned, and a lost report never blocks shutdown.
                    try:
                        await self._rpc("provider.quiesce", internal=True, deadline_at=drain_deadline,
                                        payload={**report, "state": "quiescing", "reason_code": "host_stopping"})
                    except (HostBlocked, ProtocolError):
                        break
                self._provider_reports.clear()
                await self._rpc("runtime.quiesce", internal=True, deadline_at=drain_deadline)
                response = await self._rpc("runtime.shutdown", internal=True, deadline_at=drain_deadline)
                payload = response["payload"]
                self._cordis_disposal = payload["cordis_disposal"]
                if payload["resources_remaining"] == 0 and self._cordis_disposal == "confirmed":
                    # _rpc verified the exact original shutdown frame identity.
                    shutdown_disposal_proof = original_boot
                if payload["resources_remaining"] != 0 or self._cordis_disposal != "confirmed":
                    self._cleanup_state = "unknown"
                await get_clock().wait_for(process.wait(), max(0.001, min(1.0, (drain_deadline - int(get_clock().time() * 1000)) / 1000)))
                self._reaped = True
            except (HostBlocked, ProtocolError, asyncio.TimeoutError, OSError):
                self._cordis_disposal = "unconfirmed"
        if not self._reaped:
            if getattr(process, "orderly_only", False) is True and not self._tree_served and channel_ended:
                # The tree ended without ever answering a hello: it did not start. Cordis stays blocked and the
                # worker keeps serving management, settings and repair; restarting would only fail the same way.
                # (A tree that is alive but did not answer in time is not this: the worker stops, below.)
                self._tree_not_started = True
            elif getattr(process, "orderly_only", False) is True and self.on_session_lost is not None:
                # Closing the supervisor's channel is final (#1211): no later session can start while this
                # worker runs, admitted or not, so the worker stops and the launcher restarts it.
                self.on_session_lost("plugin_tree_channel_closed")
            try:
                if process.returncode is None:
                    process.terminate()
                try:
                    await get_clock().wait_for(process.wait(), 2)
                except asyncio.TimeoutError:
                    process.kill()
                    await get_clock().wait_for(process.wait(), 2)
                self._reaped = True
                if self._cordis_disposal == "not_started":
                    self._cordis_disposal = "unconfirmed"
            except (OSError, asyncio.TimeoutError):
                self._cleanup_state = "unknown"
        if process.stdin is not None:
            process.stdin.close()
            try:
                await get_clock().wait_for(process.stdin.wait_closed(), 2)
            except (BrokenPipeError, ConnectionResetError):
                pass  # The OS already closed this pipe.
            except (OSError, asyncio.TimeoutError):
                self._cleanup_state = "unknown"
        for request_id, pending in list(self._pending.items()):
            if not pending.future.done():
                pending.future.set_exception(HostBlocked("runtime_stopped"))
            if pending.abandoned:
                pending.future.exception()  # nobody awaits it
                self._pending.pop(request_id, None)
                self._release_abandoned_key(pending)
        for name, task in self._tasks.items():
            if name != "cleanup" and task is not None and not task.done() and task is not asyncio.current_task():
                task.cancel()
        results = await asyncio.gather(*[task for name, task in self._tasks.items() if name != "cleanup" and task is not None and task is not asyncio.current_task()], return_exceptions=True)
        if any(isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError) for result in results):
            self._cleanup_state = "unknown"
        if not self._reaped:
            self._cleanup_state = "unknown"
        if (self._reaped and self._cleanup_state != "unknown"
                and shutdown_disposal_proof is not None and self.boot_nonce == shutdown_disposal_proof):
            # A confirmed original shutdown ACK plus positive reap stays confirmed
            # even when only the post-ACK wait observation timed out.
            self._cordis_disposal = "confirmed"
        # This release owns only process-local resources. Positive OS reap proves
        # pipe/listener/timer destruction even when Cordis disposal is unconfirmed.
        if self._cleanup_state != "unknown":
            self._cleanup_state = "clean"
        if self._tree_not_started:
            self.state, self.reason = "blocked", PLUGIN_TREE_NOT_STARTED
        elif self._cleanup_state == "unknown":
            self.state, self.reason = "cleanup_unknown", "owned_cleanup_unknown"
        else:
            self.state, self.reason = ("blocked", previous_reason) if preserve_blocked else ("stopped", None)
            self._plugins = [{**plugin, "state": "stopped", "reason": None} for plugin in self._plugins]


# The application's legacy Node.js Cordis host: kept for explicit `cordis_legacy` opt-in and migration tests.
cordis_host = CordisHost(native_services=True)


def canonical_cordis_host(_host: CordisHost = cordis_host) -> CordisHost:
    """Return the canonical module-init CordisHost singleton."""
    return _host


def select_composition_host(*, override: Any = None) -> Any:
    """Select the active runtime composition host (ADR-026 D3 / #1622).

    Single contract aligned with ``manage.sh``:
    - An explicit non-default ``override`` (e.g. a fresh ``CordisHost()`` or test
      monkeypatch) is returned verbatim.
    - ``RuntimeCompositionMode.CORDIS_LEGACY`` selects ``cordis_host``.
    - A ``cordis_host`` singleton explicitly started or wired in a legacy test
      (``admitting``, ``node_path``, or ``channel`` set) is honored.
    - In ``RuntimeCompositionMode.NATIVE`` (the default), ``native_host`` is
      selected unconditionally — even if a stale ``CORDIS_NODE_PATH`` exists in
      settings. ``manage.sh`` explicitly sets ``SERAPH_RUNTIME_COMPOSITION_MODE``
      to ``cordis_legacy`` only when unset + ``CORDIS_NODE_PATH`` is configured.
    """
    if override is not None and override is not cordis_host:
        return override
    from config.settings import RuntimeCompositionMode, settings
    from .native_host import native_host

    if (
        settings.runtime_composition_mode == RuntimeCompositionMode.CORDIS_LEGACY
        or cordis_host.admitting
        or cordis_host.node_path is not None
        or cordis_host.channel is not None
    ):
        return cordis_host
    return native_host


active_composition_host = select_composition_host
