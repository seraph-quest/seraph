"""Fixed reviewed profile and package/toolchain validation; no dynamic loading."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
from dataclasses import dataclass, replace
from typing import Any

from src.utils.clock import get_clock

from .protocol import ProtocolError, closed, decode_json

CORDIS_VERSION = "4.0.0-rc.10"
CORDIS_INTEGRITY = "sha512-xG90nPNQxR272cC4lR/m5LHevegIJvdddQBlKdEAdGz3n+zgH5lsgkg8o9fc2P3T/f+pO5D7FN1HZvkNBiABnw=="
NPM_VERSION = "11.8.0"
PACKAGE_ROOT = Path(__file__).resolve().parents[3] / "runtime" / "cordis"
BUILD_FILES = (
    'package.json',
    'package-lock.json',
    'profile.json',
    'tsconfig.json',
    'scripts/toolchain.mjs',
    'scripts/build-manifest.mjs',
    'src/bootstrap.ts',
    'src/managed.ts',
    'src/worker_host.ts',
    'src/tree_process.ts',
    'src/composition.ts',
    'src/protocol.ts',
    'src/resources.ts',
    'src/contracts/client.ts',
    'src/contracts/methods.ts',
    'src/contracts/schema.ts',
    'src/contracts/state.ts',
    'src/contracts/authority.ts',
    'src/contracts/goals.ts',
    'src/contracts/tasks.ts',
    'src/contracts/capabilities.ts',
    'src/contracts/inference.ts',
    'src/contracts/memory.ts',
    'src/contracts/artifacts.ts',
    'src/contracts/audit.ts',
    'src/contracts/research.ts',
    'src/contracts/conversation.ts',
    'src/contracts/scheduler.ts',
    'src/contracts/dispatch.ts',
    'src/contracts/connections.ts',
    'src/contracts/agent_presets.ts',
    'src/contracts/agent_loop.ts',
    'src/contracts/guardian.ts',
    'src/contracts/delegation.ts',
    'src/contracts/board_workers.ts',
    'src/contracts/source_extraction.ts',
    'src/plugins/index.ts',
    'src/plugins/proxy.ts',
    'src/plugins/state/index.ts',
    'src/plugins/authority/index.ts',
    'src/plugins/goals/index.ts',
    'src/plugins/tasks/index.ts',
    'src/plugins/capabilities/index.ts',
    'src/plugins/inference/index.ts',
    'src/plugins/memory/index.ts',
    'src/plugins/artifacts/index.ts',
    'src/plugins/audit/index.ts',
    'src/plugins/research/index.ts',
    'src/plugins/conversation/index.ts',
    'src/plugins/scheduler/index.ts',
    'src/plugins/dispatch/index.ts',
    'src/plugins/connections/index.ts',
    'src/plugins/agent_presets/index.ts',
    'src/plugins/agent_loop/index.ts',
    'src/plugins/guardian/index.ts',
    'src/plugins/delegation/index.ts',
    'src/plugins/board_workers/index.ts',
    'src/plugins/source_extraction/index.ts',
    'src/plugins/source_extraction/html.ts',
    'src/plugins/source_extraction/html-entities.ts',
    'src/plugins/source_extraction/rss-atom.ts',
    'src/plugins/research/guardian.ts',
    'src/providers/goal-plan.ts',
    'src/contracts/python_host.ts',
    'src/plugins/python_host/index.ts',
    'src/contracts/settings.ts',
    'src/plugins/settings/index.ts',
    'src/contracts/http.ts',
    'src/plugins/http/index.ts',
    'src/contracts/websocket.ts',
    'src/plugins/websocket/index.ts',
    'src/contracts/browser.ts',
    'src/plugins/browser/index.ts',
    'src/contracts/observer.ts',
    'src/plugins/observer/index.ts',
    'src/contracts/channels.ts',
    'src/plugins/channels/index.ts',
    'src/contracts/coach.ts',
    'src/plugins/coach/index.ts',
    'src/contracts/documents.ts',
    'src/plugins/documents/index.ts',
    'src/contracts/sandbox.ts',
    'src/plugins/sandbox/index.ts',
    'src/contracts/repository.ts',
    'src/plugins/repository/index.ts',
    'src/contracts/external_adapters.ts',
    'src/plugins/external_adapters/index.ts',
    'src/contracts/mail.ts',
    'src/plugins/mail/index.ts',
    'src/contracts/calendar.ts',
    'src/plugins/calendar/index.ts',
    'src/contracts/github.ts',
    'src/plugins/github/index.ts',
    'src/contracts/connectors.ts',
    'src/plugins/connectors/index.ts',
    # #1553 M1: each reviewed connector's manifest (``connectors/<id>.json`); JSON has no compiled twin.
    'connectors/gmail.json',
    'connectors/google_calendar.json',
    'connectors/github.json',
    'connectors/forgejo.json',
    'dist/src/bootstrap.js',
    'dist/src/managed.js',
    'dist/src/worker_host.js',
    'dist/src/tree_process.js',
    'dist/src/composition.js',
    'dist/src/protocol.js',
    'dist/src/resources.js',
    'dist/src/contracts/client.js',
    'dist/src/contracts/methods.js',
    'dist/src/contracts/schema.js',
    'dist/src/contracts/state.js',
    'dist/src/contracts/authority.js',
    'dist/src/contracts/goals.js',
    'dist/src/contracts/tasks.js',
    'dist/src/contracts/capabilities.js',
    'dist/src/contracts/inference.js',
    'dist/src/contracts/memory.js',
    'dist/src/contracts/artifacts.js',
    'dist/src/contracts/audit.js',
    'dist/src/contracts/research.js',
    'dist/src/contracts/conversation.js',
    'dist/src/contracts/scheduler.js',
    'dist/src/contracts/dispatch.js',
    'dist/src/contracts/connections.js',
    'dist/src/contracts/agent_presets.js',
    'dist/src/contracts/agent_loop.js',
    'dist/src/contracts/guardian.js',
    'dist/src/contracts/delegation.js',
    'dist/src/contracts/board_workers.js',
    'dist/src/contracts/source_extraction.js',
    'dist/src/plugins/index.js',
    'dist/src/plugins/proxy.js',
    'dist/src/plugins/state/index.js',
    'dist/src/plugins/authority/index.js',
    'dist/src/plugins/goals/index.js',
    'dist/src/plugins/tasks/index.js',
    'dist/src/plugins/capabilities/index.js',
    'dist/src/plugins/inference/index.js',
    'dist/src/plugins/memory/index.js',
    'dist/src/plugins/artifacts/index.js',
    'dist/src/plugins/audit/index.js',
    'dist/src/plugins/research/index.js',
    'dist/src/plugins/conversation/index.js',
    'dist/src/plugins/scheduler/index.js',
    'dist/src/plugins/dispatch/index.js',
    'dist/src/plugins/connections/index.js',
    'dist/src/plugins/agent_presets/index.js',
    'dist/src/plugins/agent_loop/index.js',
    'dist/src/plugins/guardian/index.js',
    'dist/src/plugins/delegation/index.js',
    'dist/src/plugins/board_workers/index.js',
    'dist/src/plugins/source_extraction/index.js',
    'dist/src/plugins/source_extraction/html.js',
    'dist/src/plugins/source_extraction/html-entities.js',
    'dist/src/plugins/source_extraction/rss-atom.js',
    'dist/src/plugins/research/guardian.js',
    'dist/src/providers/goal-plan.js',
    'dist/src/contracts/python_host.js',
    'dist/src/plugins/python_host/index.js',
    'dist/src/contracts/settings.js',
    'dist/src/plugins/settings/index.js',
    'dist/src/contracts/http.js',
    'dist/src/plugins/http/index.js',
    'dist/src/contracts/websocket.js',
    'dist/src/plugins/websocket/index.js',
    'dist/src/contracts/browser.js',
    'dist/src/plugins/browser/index.js',
    'dist/src/contracts/observer.js',
    'dist/src/plugins/observer/index.js',
    'dist/src/contracts/channels.js',
    'dist/src/plugins/channels/index.js',
    'dist/src/contracts/coach.js',
    'dist/src/plugins/coach/index.js',
    'dist/src/contracts/documents.js',
    'dist/src/plugins/documents/index.js',
    'dist/src/contracts/sandbox.js',
    'dist/src/plugins/sandbox/index.js',
    'dist/src/contracts/repository.js',
    'dist/src/plugins/repository/index.js',
    'dist/src/contracts/external_adapters.js',
    'dist/src/plugins/external_adapters/index.js',
    'dist/src/contracts/mail.js',
    'dist/src/plugins/mail/index.js',
    'dist/src/contracts/calendar.js',
    'dist/src/plugins/calendar/index.js',
    'dist/src/contracts/github.js',
    'dist/src/plugins/github/index.js',
    'dist/src/contracts/connectors.js',
    'dist/src/plugins/connectors/index.js',
)
PACKAGE_FILES = (*BUILD_FILES, "dist/build-manifest.json")
# Child gets no PATH/HOME/config or credentials. Absolute argv needs no lookup.
CHILD_ENV = {"LANG": "C.UTF-8", "TZ": "UTC"}
KNOWN_PLUGIN = "seraph.host-lifecycle@1.0.0"
KNOWN_PLUGINS = (KNOWN_PLUGIN, 'seraph.state.v1', 'seraph.authority.v1', 'seraph.goals.v1', 'seraph.tasks.v1', 'seraph.capabilities.v1', 'seraph.inference.v1', 'seraph.memory.v1', 'seraph.artifacts.v1', 'seraph.audit.v1', 'seraph.research.v1', 'seraph.conversation.v1', 'seraph.scheduler.v1', 'seraph.dispatch.v1', 'seraph.connections.v1', 'seraph.agent-presets.v1', 'seraph.agent-loop.v1', 'seraph.guardian.v1', 'seraph.delegation.v1', 'seraph.board-workers.v1', 'seraph.source-extraction.v1', 'seraph.goal-plan.v1', 'seraph.guardian-research.v1', 'seraph.python-host.v1', 'seraph.settings.v1', 'seraph.http.v1', 'seraph.websocket.v1', 'seraph.browser.v1', 'seraph.observer.v1', 'seraph.channels.v1', 'seraph.documents.v1',
                 'seraph.sandbox.v1',
                 'seraph.repository.v1',
                 'seraph.external-adapters.v1',
                 'seraph.mail.v1',
                 'seraph.calendar.v1',
                 'seraph.github.v1',
                 'seraph.connectors.v1',
                 'seraph.coach.v1')


# Python always hosts state, authority and audit (#1024); their facades and the
# host plugin can never be removed or made optional by profile configuration.
MANDATORY_PLUGINS = (KNOWN_PLUGIN, 'seraph.state.v1', 'seraph.authority.v1', 'seraph.audit.v1')
# Declared, fixed provider dependencies (mirror of runtime/cordis/src/composition.ts
# and runtime_plugins.worker.DEPENDENCIES); a profile can neither add nor drop one.
PLUGIN_DEPENDENCIES: dict[str, tuple[str, ...]] = {
    'seraph.authority.v1': ('seraph.state.v1',),
    'seraph.coach.v1': ('seraph.state.v1', 'seraph.authority.v1', 'seraph.audit.v1', 'seraph.goals.v1'),
    'seraph.audit.v1': ('seraph.state.v1',),
    'seraph.tasks.v1': ('seraph.state.v1', 'seraph.authority.v1'),
    'seraph.goals.v1': ('seraph.state.v1', 'seraph.authority.v1'),
    'seraph.artifacts.v1': ('seraph.state.v1', 'seraph.authority.v1'),
    'seraph.memory.v1': ('seraph.state.v1', 'seraph.authority.v1', 'seraph.audit.v1'),
}
# Closed per-plugin configuration fields; only source extraction and connectors are configurable.
PLUGIN_CONFIG_FIELDS: dict[str, frozenset[str]] = {identifier: frozenset() for identifier in KNOWN_PLUGINS}
PLUGIN_CONFIG_FIELDS["seraph.source-extraction.v1"] = frozenset({"formats"})
# #1309: reviewed connector id -> the sha256 of its manifest file.
CONNECTORS_PLUGIN = "seraph.connectors.v1"
PLUGIN_CONFIG_FIELDS[CONNECTORS_PLUGIN] = frozenset({"providers"})
_SHA256 = re.compile(r"[a-f0-9]{64}\Z")
# Mirror of runtime/cordis/src/plugins/source_extraction/index.ts.
SOURCE_MEDIA_TYPES = ("text/plain", "text/html", "application/rss+xml", "application/atom+xml",
                      "application/xml", "text/xml")
SOURCE_FORMAT_PROVIDERS = frozenset({"plain-text", "html-text", "rss-atom"})
# Provider implementations beyond each domain's own index/contract files.
EXTRA_PLUGIN_FILES = {
    "seraph.source-extraction.v1": ("src/plugins/source_extraction/html.ts", "src/plugins/source_extraction/html-entities.ts",
                                    "src/plugins/source_extraction/rss-atom.ts"),
    "seraph.goal-plan.v1": ("src/providers/goal-plan.ts", "src/contracts/research.ts"),
    "seraph.guardian-research.v1": ("src/plugins/research/guardian.ts", "src/contracts/research.ts"),
    # #1309/#1553 M1: each reviewed connector's manifest (``connectors/<id>.json``); JSON has no compiled twin.
    CONNECTORS_PLUGIN: ("connectors/gmail.json", "connectors/google_calendar.json", "connectors/github.json",
                        "connectors/forgejo.json"),
}


# App bundles a ``seraph.yaml`` profile may drop, and the interface plugins each one holds (#1210): mirror of
# runtime/cordis/src/composition.ts. Every other plugin is trust or core and is always composed.
DROPPABLE_BUNDLES: dict[str, tuple[str, ...]] = {
    "seraph-cockpit": ("seraph.settings.v1", "seraph.http.v1", "seraph.websocket.v1"),
    "seraph-channels": ("seraph.channels.v1",),
    "seraph-edge": ("seraph.observer.v1",),
    "seraph-coach": ("seraph.coach.v1",),
}


class CompositionBlocked(ValueError):
    def __init__(self, reason: str, detail: str | None = None):
        super().__init__(reason)
        self.reason = reason
        # Plain operator text for the offline CLI only (e.g. the npm version found); never a reason code.
        self.detail = detail


@dataclass(frozen=True)
class ReviewedComposition:
    root: Path
    node: Path
    node_version: str
    profile: dict[str, Any]
    composition_digest: str
    package_digest: str
    # Per-plugin implementation/config identity derived from the verified
    # build manifest; the child must report exactly these digests.
    plugin_digests: dict[str, str] | None = None
    # The app bundles the booted profile drops; the child composes none of their plugins (#1210).
    dropped: tuple[str, ...] = ()

    @property
    def entrypoint(self) -> Path:
        return self.root / "dist/src/bootstrap.js"

    @property
    def managed_entrypoint(self) -> Path:
        """The supervisor ``backend/managed_entry.py`` execs (#1210)."""
        return self.root / "dist/src/managed.js"

    @property
    def child_argv(self) -> tuple[str, ...]:
        """The child's closed argv: the reviewed entrypoint and, when something is dropped, its scope."""
        scope = ("--drop=" + ",".join(self.dropped),) if self.dropped else ()
        return (str(self.node), str(self.entrypoint), *scope)


def validate_connector_providers(providers: Any, *, root: Path) -> dict[str, str]:
    """#1309: each composed connector must be reviewed and its manifest present, valid and unchanged.

    Raises ``ProtocolError("unknown connector provider")`` for a shape or
    registry refusal, else ``CompositionBlocked`` with
    ``connector_manifest_missing``, ``connector_manifest_invalid`` or
    ``connector_manifest_changed``. Reads only the reviewed package files.
    """
    from src.connectors.manifest import (CONNECTOR_PROVIDERS, MAX_MANIFEST_BYTES, ConnectorManifestInvalid,
                                         load_manifest, manifest_digest)
    if type(providers) is not dict or len(providers) > len(CONNECTOR_PROVIDERS):
        raise ProtocolError("unknown connector provider")
    for connector_id, digest in providers.items():
        entry = CONNECTOR_PROVIDERS.get(connector_id)
        if entry is None or type(digest) is not str or not _SHA256.fullmatch(digest):
            raise ProtocolError("unknown connector provider")
        if entry.manifest_path not in EXTRA_PLUGIN_FILES[CONNECTORS_PLUGIN] or not entry.manifest_path.endswith(".json"):
            raise CompositionBlocked("connector_manifest_missing")
        path = root / entry.manifest_path
        try:
            if path.resolve(strict=True) != path or not path.is_file():
                raise CompositionBlocked("connector_manifest_missing")
            data = path.read_bytes()[:MAX_MANIFEST_BYTES + 1]
        except OSError as exc:
            raise CompositionBlocked("connector_manifest_missing") from exc
        try:
            manifest = load_manifest(data, connector_id=connector_id)
        except ConnectorManifestInvalid as exc:
            raise CompositionBlocked("connector_manifest_invalid") from exc
        if manifest.provider_kind != "native":
            # An MCP manifest is a generated view of an installed server (#1309 S6), never a reviewed provider.
            raise CompositionBlocked("connector_manifest_invalid")
        if manifest_digest(data) != digest:
            raise CompositionBlocked("connector_manifest_changed")
    return providers


def validate_profile(value: Any, *, root: Path = PACKAGE_ROOT) -> dict[str, Any]:
    profile = closed(value, {"protocol", "profile_id", "plugins"})
    if type(profile["protocol"]) is not int or profile["protocol"] != 1 or profile["profile_id"] != "seraph-cordis-bootstrap-v1":
        raise ProtocolError("invalid reviewed profile")
    plugins = profile["plugins"]
    if type(plugins) is not list or not 1 <= len(plugins) <= len(KNOWN_PLUGINS):
        raise ProtocolError("required host plugin missing")
    cursor = 0
    for spec in plugins:
        closed(spec, {"id", "required", "dependencies", "config"})
        # Literal registry order: no duplicates or unknown IDs. Providers
        # outside the mandatory set may be optional; their methods then
        # return typed blocks.
        try:
            position = KNOWN_PLUGINS.index(spec["id"], cursor)
        except ValueError as exc:
            raise ProtocolError("unknown or invalid plugin") from exc
        if (type(spec["required"]) is not bool
                or (spec["id"] == "seraph.coach.v1" and spec["required"])
                or type(spec["dependencies"]) is not list
                or spec["dependencies"] != list(PLUGIN_DEPENDENCIES.get(spec["id"], ()))):
            raise ProtocolError("unknown or invalid plugin")
        cursor = position + 1
        closed(spec["config"], set(PLUGIN_CONFIG_FIELDS[spec["id"]]))
        if spec["id"] == "seraph.source-extraction.v1":
            formats = spec["config"]["formats"]
            if (type(formats) is not dict or len(formats) > len(SOURCE_MEDIA_TYPES)
                    or any(key not in SOURCE_MEDIA_TYPES or value not in SOURCE_FORMAT_PROVIDERS
                           for key, value in formats.items())):
                raise ProtocolError("invalid source formats")
        if spec["id"] == CONNECTORS_PLUGIN:
            validate_connector_providers(spec["config"]["providers"], root=root)
    if plugins[0]["id"] != KNOWN_PLUGIN or plugins[0]["required"] is not True:
        raise ProtocolError("required host plugin missing")
    required = {spec["id"] for spec in plugins if spec["required"] is True}
    if any(identifier not in required for identifier in MANDATORY_PLUGINS):
        raise ProtocolError("required provider missing")
    return profile


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def plugin_files(identifier: str) -> tuple[str, ...]:
    """Mirror of runtime/cordis/src/composition.ts ``pluginFiles``."""
    if identifier == KNOWN_PLUGIN:
        return ("src/composition.ts", "dist/src/composition.js")
    match = re.fullmatch(r"seraph\.([a-z-]+)\.v1", identifier)
    if match is None or identifier not in KNOWN_PLUGINS:
        raise ProtocolError("unknown plugin")
    common = ("src/plugins/proxy.ts", "dist/src/plugins/proxy.js", "src/contracts/methods.ts",
              "dist/src/contracts/methods.js", "src/contracts/schema.ts", "dist/src/contracts/schema.js")
    extra = tuple(item for path in EXTRA_PLUGIN_FILES.get(identifier, ())
                  for item in ((path,) if path.endswith(".json") else (path, "dist/" + path[:-3] + ".js")))
    if identifier in {"seraph.goal-plan.v1", "seraph.guardian-research.v1"}:
        return (*extra, *common)
    name = match[1].replace("-", "_", 1)
    return (f"src/plugins/{name}/index.ts", f"dist/src/plugins/{name}/index.js", f"src/contracts/{name}.ts",
            f"dist/src/contracts/{name}.js", *common, *extra)


def plugin_config_digest(identifier: str, profile: dict[str, Any]) -> str:
    """Digest of one plugin's reviewed config, as the Cordis provider reports it."""
    spec = next(item for item in profile["plugins"] if item["id"] == identifier)
    return hashlib.sha256(_canonical(spec["config"]).encode()).hexdigest()


def plugin_digest(spec: dict[str, Any], files: dict[str, str]) -> str:
    hashes = {path: files[path] for path in plugin_files(spec["id"])}
    return hashlib.sha256(_canonical({"id": spec["id"], "required": spec["required"], "config": spec["config"],
                                      "files": hashes}).encode()).hexdigest()


def _trusted_file(path: Path, *, executable: bool = False) -> None:
    try:
        metadata = path.stat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & stat.S_IWOTH or metadata.st_uid not in {os.getuid(), 0} or (executable and not os.access(path, os.X_OK)):
            raise CompositionBlocked("unreviewed_runtime_path")
    except OSError as exc:
        raise CompositionBlocked("runtime_package_missing") from exc


# A liveness bound, never a support test (#1424). The first time macOS runs a
# new or copied Node binary it checks it first (Gatekeeper/XProtect), which can
# take many seconds, so how long the probe takes never decides support. A probe
# still running after this long is a hung binary: it is killed and reported as
# ``node_probe_unresponsive`` (probed again on the next start), never as
# ``node_unsupported`` or ``node_unavailable``. The host's start path awaits the
# probe as an asyncio child (``reviewed_composition_async``), so the event loop
# keeps serving while it runs and a cancellation (shutdown, a fence) kills and
# reaps it at once. The synchronous ``reviewed_node`` is only for the offline
# CLI, the composition dump and the managed entry (#1210), which run with no
# event loop to block. The managed entry waits without this bound: nothing
# else runs yet, and its answer decides how Seraph starts.
NODE_PROBE_LIVENESS_SECONDS = 120.0
_NODE_VERSION = re.compile(r"v(\d+)\.(\d+)\.(\d+)")


def version_manager_shim(path: Path) -> str | None:
    """The version manager whose shim ``path`` is, ``"version manager"`` for another ``shims`` dir, else ``None``.

    A shim (asdf, mise, nodenv, volta) is a launcher that needs the manager's
    shell environment, so it fails under ``CHILD_ENV``. It is never run here:
    ``manage.sh`` (``node_shim_manager``, the same rule) resolves it in the
    operator's shell with the manager's own ``which`` and passes the real Node.
    """
    parts = path.parts
    if path.name == "volta-shim" or parts[-3:-1] == (".volta", "bin"):
        return "volta"
    if len(parts) < 2 or parts[-2] != "shims":
        return None
    above = "/".join(parts[:-2]).lower()
    for marker, manager in (("asdf", "asdf"), ("mise", "mise"), ("rtx", "mise"), ("nodenv", "nodenv")):
        if marker in above:
            return manager
    return "version manager"


def _node_candidate(node_path: Path | None) -> Path:
    if node_path is None:
        found = shutil.which("node")
        if found is None:
            raise CompositionBlocked("node_missing")
        node_path = Path(found)
    try:
        node = node_path.resolve(strict=True)
    except OSError as exc:
        raise CompositionBlocked("node_missing") from exc
    manager = version_manager_shim(node_path) or version_manager_shim(node)
    if manager:
        which = f"`{manager} which node`" if manager != "version manager" else "your version manager"
        raise CompositionBlocked("node_is_version_manager_shim",
                                 f"{node_path} is a version-manager shim ({manager}), which cannot run without your shell. Fix: set "
                                 f"CORDIS_NODE_PATH to the real node binary (the path {which} prints).")
    _trusted_file(node, executable=True)
    return node


def _supported_version(stdout: bytes) -> str:
    try:
        version = stdout.decode("ascii").strip()
    except UnicodeError as exc:
        raise CompositionBlocked("node_unavailable") from exc
    match = _NODE_VERSION.fullmatch(version)
    if match is None or not ((int(match[1]) == 22 and int(match[2]) >= 12) or int(match[1]) == 24):
        raise CompositionBlocked("node_unsupported")
    return version


def reviewed_node(node_path: Path | None = None, *,
                  liveness_seconds: float | None = NODE_PROBE_LIVENESS_SECONDS) -> tuple[Path, str]:
    """Synchronous probe for callers with no event loop (CLI, offline dump)."""
    node = _node_candidate(node_path)
    try:
        result = subprocess.run([str(node), "--version"], env=CHILD_ENV, close_fds=True,
                                capture_output=True, timeout=liveness_seconds, check=True)
    except subprocess.TimeoutExpired as exc:
        raise CompositionBlocked("node_probe_unresponsive") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise CompositionBlocked("node_unavailable") from exc
    return node, _supported_version(result.stdout)


async def _probe_node_version(node: Path) -> bytes:
    """Run ``node --version`` as an asyncio child; kill and reap it on any early exit."""
    # The spawn is shielded: a start cancelled while the child is being created
    # still gets its handle, so the child is killed and reaped, never lost.
    spawn = asyncio.ensure_future(asyncio.create_subprocess_exec(
        str(node), "--version", env=CHILD_ENV, close_fds=True, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL))
    try:
        process = await asyncio.shield(spawn)
    except asyncio.CancelledError:
        try:
            process = await spawn
        except OSError:
            raise asyncio.CancelledError() from None
        await _reap_probe(process)
        raise
    except OSError as exc:
        raise CompositionBlocked("node_unavailable") from exc
    try:
        stdout, _ = await get_clock().wait_for(process.communicate(), NODE_PROBE_LIVENESS_SECONDS)
    except BaseException as exc:
        await _reap_probe(process)
        if isinstance(exc, TimeoutError):
            raise CompositionBlocked("node_probe_unresponsive") from exc
        raise
    if process.returncode != 0:
        raise CompositionBlocked("node_unavailable")
    return stdout


async def _reap_probe(process: asyncio.subprocess.Process) -> None:
    """Kill the probe child, reap it and drain its pipe, so no transport outlives the probe."""
    if process.returncode is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass
    # Shielded so a second cancellation cannot leave the child or its pipe behind;
    # communicate() reads stdout to EOF and waits for exit, which closes the transport.
    await asyncio.shield(process.communicate())


async def reviewed_node_async(node_path: Path | None = None) -> tuple[Path, str]:
    """The reviewed Node and its version, probed without blocking the event loop (#1424)."""
    node = _node_candidate(node_path)
    return node, _supported_version(await _probe_node_version(node))


async def reviewed_composition_async(*, node_path: Path | None = None,
                                     root: Path = PACKAGE_ROOT) -> ReviewedComposition:
    """``reviewed_composition`` for the host's async start path: the Node probe never blocks the loop."""
    node, version = await reviewed_node_async(node_path)
    return _reviewed_package(node, version, root)


def reviewed_composition(*, node_path: Path | None = None, root: Path = PACKAGE_ROOT,
                         liveness_seconds: float | None = NODE_PROBE_LIVENESS_SECONDS) -> ReviewedComposition:
    node, version = reviewed_node(node_path, liveness_seconds=liveness_seconds)
    return _reviewed_package(node, version, root)


def scoped_composition(reviewed: ReviewedComposition, bundles: tuple[str, ...] | None) -> ReviewedComposition:
    """The reviewed package composed for a profile's selected ``bundles``; ``None`` drops all opt-in bundles.

    The child gets the dropped bundles in its argv and derives the same scoped
    profile and digest from the same reviewed files, so it neither composes nor
    answers for an interface the profile leaves out. Selecting every bundle is
    exactly the unscoped composition.
    """
    from .profiles import OPT_IN_BUNDLES
    dropped = tuple(name for name in DROPPABLE_BUNDLES
                    if (name in OPT_IN_BUNDLES if bundles is None else name not in bundles))
    if not dropped:
        return reviewed
    removed = {identifier for name in dropped for identifier in DROPPABLE_BUNDLES[name]}
    profile = {**reviewed.profile,
               "plugins": [spec for spec in reviewed.profile["plugins"] if spec["id"] not in removed]}
    return replace(reviewed, profile=profile, composition_digest=_composition_digest(profile), dropped=dropped,
                   plugin_digests={name: value for name, value in (reviewed.plugin_digests or {}).items()
                                   if name not in removed})


def _composition_digest(profile: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(profile, separators=(",", ":"), sort_keys=True).encode()).hexdigest()


def _reviewed_package(node: Path, version: str, root: Path) -> ReviewedComposition:
    try:
        if root != root.resolve(strict=True) or not root.is_dir() or root.stat().st_mode & stat.S_IWOTH:
            raise CompositionBlocked("unreviewed_runtime_path")
        if not (root / "node_modules/cordis/package.json").is_file():
            # Locked dependencies were never installed (npm ci from the lockfile). Checked before the
            # built files: a fresh checkout has neither, and no build works until this is fixed (#1210).
            raise CompositionBlocked("build_dependencies_missing")
        for name in PACKAGE_FILES:
            path = root / name
            if path.resolve(strict=True) != path:
                raise CompositionBlocked("unreviewed_runtime_path")
            _trusted_file(path)
        profile = validate_profile(decode_json((root / "profile.json").read_bytes()), root=root)
        manifest = decode_json((root / "package.json").read_bytes())
        lock = decode_json((root / "package-lock.json").read_bytes())
        installed_path = root / "node_modules/cordis/package.json"
        if installed_path.resolve(strict=True) != installed_path:
            raise CompositionBlocked("unreviewed_runtime_path")
        _trusted_file(installed_path)
        installed = decode_json(installed_path.read_bytes())
        if manifest.get("packageManager") != f"npm@{NPM_VERSION}" or manifest.get("dependencies", {}).get("cordis") != CORDIS_VERSION or lock.get("lockfileVersion") != 3:
            raise CompositionBlocked("package_pin_mismatch")
        package = lock.get("packages", {}).get("node_modules/cordis", {})
        if package.get("version") != CORDIS_VERSION or package.get("integrity") != CORDIS_INTEGRITY or installed.get("version") != CORDIS_VERSION:
            raise CompositionBlocked("package_pin_mismatch")
        build = closed(decode_json((root / "dist/build-manifest.json").read_bytes()), {"format", "npm_version", "files"})
        files = closed(build["files"], set(BUILD_FILES))
        if type(build["format"]) is not int or build["format"] != 1 or build["npm_version"] != NPM_VERSION:
            raise CompositionBlocked("build_receipt_invalid")
        digest = hashlib.sha256()
        for name in PACKAGE_FILES:
            contents = (root / name).read_bytes()
            if name in files and files[name] != hashlib.sha256(contents).hexdigest():
                raise CompositionBlocked("runtime_build_stale")
            digest.update(name.encode("ascii") + b"\0" + contents + b"\0")
        composition_digest = _composition_digest(profile)
        digests = {spec["id"]: plugin_digest(spec, files) for spec in profile["plugins"]}
        return ReviewedComposition(root, node, version, profile, composition_digest, digest.hexdigest(), digests)
    except CompositionBlocked:
        raise
    except (OSError, ProtocolError, AttributeError, TypeError, KeyError, ValueError) as exc:
        raise CompositionBlocked("runtime_package_invalid_or_missing") from exc
