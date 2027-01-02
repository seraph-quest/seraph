"""ADR-026 D3 Native Python + Rust plugin composition host (#1622).

Retires the Node.js ``runtime/cordis`` child host off Seraph's default boot
path while preserving every ADR-026 / ADR-036 structural invariant:

* Typed services (``seraph.<noun>.vN``) with explicit dependency DAG validation
  (missing or cyclic dependencies fail closed before any work is admitted).
* Fail-closed pinned ``seraph-trust`` bundle (``trust.PINNED_DOMAINS``,
  including non-transferable ``seraph.python-host.v1``): cannot be omitted,
  disabled, shadowed, or replaced by untrusted capability packs.
* Deterministic package and composition digests bound to the active profile's
  bundles (``profiles.PROFILES``) and monotonic fenced epochs
  (``RuntimeCompositionState``).
* Explicit Tier 2 Rust service descriptor projection (``seraph-mcp-host``,
  ``seraph-daemon``, ``seraph-protocol``) for status/composition dumps without
  turning Rust into a second canonical store or authority owner.
* Clean lifecycle disposal with zero Node.js subprocesses, zero leaked tasks,
  threads, or locks.

Importing this module starts nothing.
"""
from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
import hashlib
import inspect
import json
from pathlib import Path
import re
import secrets
from types import MappingProxyType
from typing import Any

from src.utils.clock import get_clock

from .composition import DROPPABLE_BUNDLES, PLUGIN_DEPENDENCIES
from .ownership import DOMAINS, legacy_composition_digest
from .profiles import BUNDLE_NAMES, OPT_IN_BUNDLES, booted_profile
from .trust import DOMAIN_BUNDLES, PINNED_DOMAINS, TRUST_BUNDLE, is_pinned_domain

_SERVICE_DOMAIN_RE = re.compile(r"^seraph\.[a-z0-9-]+\.v[1-9][0-9]*\Z")
_MAX_CALLBACK_TRACKED_INVOCATIONS = 4096

# Explicit service-level dependencies beyond composition.PLUGIN_DEPENDENCIES,
# mirroring the reviewed domain topology (cutover prerequisites and core trust
# anchors) so the native DAG validator enforces a complete, acyclic graph.
_NATIVE_EXTRA_DEPENDENCIES: Mapping[str, tuple[str, ...]] = MappingProxyType({
    "seraph.agent-loop.v1": ("seraph.agent-presets.v1",),
    "seraph.guardian.v1": ("seraph.agent-presets.v1",),
    "seraph.delegation.v1": ("seraph.agent-presets.v1", "seraph.agent-loop.v1"),
    "seraph.board-workers.v1": ("seraph.agent-presets.v1",),
    "seraph.dispatch.v1": ("seraph.scheduler.v1",),
    "seraph.http.v1": ("seraph.settings.v1",),
    "seraph.websocket.v1": ("seraph.http.v1",),
})


class CompositionHostKind(StrEnum):
    """Identifies which composition host owns runtime lifecycle coordination."""

    NATIVE_PYTHON_RUST = "native_python_rust"
    CORDIS_LEGACY = "cordis_legacy"


class ServiceTrustBoundary(StrEnum):
    """ADR-026 three trust boundaries for composed services."""

    TRUSTED_RUNTIME_PLUGIN = "trusted_runtime_plugin"
    AUTHORED_CAPABILITY_PACK = "authored_capability_pack"
    EXTERNAL_ADAPTER = "external_adapter"


class RustEdgeServiceKind(StrEnum):
    """Tier 2 Rust workspace crates exposed as edge/protocol services."""

    MCP_HOST = "seraph-mcp-host"
    DAEMON = "seraph-daemon"
    PROTOCOL = "seraph-protocol"


class NativeHostState(StrEnum):
    """Lifecycle states of ``NativeCompositionHost``."""

    STOPPED = "stopped"
    READY = "ready"
    QUIESCING = "quiescing"
    BLOCKED = "blocked"


_HEALTHY_PROVIDER_REPORT_STATES: frozenset[str] = frozenset({
    "active",
    NativeHostState.READY.value,
})


def _worker_reported_domains() -> frozenset[str]:
    """Worker-backed domains that must report health whenever a report source is bound."""
    from .worker import PROVIDERS, PYTHON_ONLY

    return frozenset(f"seraph.{name}.v1" for name in PROVIDERS if name not in PYTHON_ONLY)


def _failure_reason_for(exc: BaseException, default: str = "native_provider_reports_failed") -> str:
    """Extract a typed reason from ``NativeCompositionError``, ``HostBlocked``, or ``ProviderHandshakeDeferred``."""
    from .bridge import HostBlocked

    explicit = getattr(exc, "reason_code", None) or getattr(exc, "reason", None)
    if explicit:
        return str(explicit)
    if isinstance(exc, HostBlocked) and exc.args and isinstance(exc.args[0], str) and exc.args[0].strip():
        return exc.args[0].strip()
    return default


def _evaluate_provider_report(
    report: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    *,
    required: bool = False,
) -> tuple[bool, str | None]:
    """Return ``(healthy, failure_reason)`` for a provider report or list of reports.

    Fails closed when a required worker domain has no report or when any
    duplicate report for a domain is unhealthy.
    """
    if report is None:
        if required:
            return False, "native_provider_report_missing"
        return True, None
    entries: Sequence[Mapping[str, Any]] = (
        (report,) if isinstance(report, Mapping) else tuple(report)
    )
    if not entries:
        if required:
            return False, "native_provider_report_missing"
        return True, None
    for entry in entries:
        state = str(entry.get("state") or "").strip().lower()
        reason = str(entry.get("reason_code") or entry.get("reason") or "").strip() or None
        if state not in _HEALTHY_PROVIDER_REPORT_STATES:
            return False, reason or f"native_provider_{state or 'unknown'}"
    return True, None


class NativeCompositionError(ValueError):
    """Fail-closed native composition validation failure with a typed reason code."""

    def __init__(self, reason_code: str, detail: str | None = None) -> None:
        self.reason_code = reason_code
        super().__init__(detail or reason_code)


@dataclass(frozen=True)
class NativeServiceSpec:
    """Typed declaration of one Tier 1 Python runtime plugin service."""

    domain: str
    bundle: str
    dependencies: tuple[str, ...] = ()
    pinned: bool = False
    trust_boundary: ServiceTrustBoundary = ServiceTrustBoundary.TRUSTED_RUNTIME_PLUGIN
    provider: str = "python"


@dataclass(frozen=True)
class RustEdgeServiceDescriptor:
    """Secret-free projection of a Tier 2 Rust service edge component.

    Tier 2 Rust services never become a second canonical store or authority
    owner; Tier 1 Python core retains canonical authority and state ownership.
    """

    service_id: RustEdgeServiceKind
    protocol: str
    configured: bool
    state: str
    tier: str = "tier2_rust_edge"
    trust_boundary: ServiceTrustBoundary = ServiceTrustBoundary.EXTERNAL_ADAPTER
    authority_owner: str = "tier1_python_core"
    canonical_store_owner: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "service_id": self.service_id.value,
            "tier": self.tier,
            "trust_boundary": self.trust_boundary.value,
            "authority_owner": self.authority_owner,
            "canonical_store_owner": self.canonical_store_owner,
            "protocol": self.protocol,
            "configured": self.configured,
            "state": self.state,
        }


@dataclass(frozen=True)
class NativeReviewedComposition:
    """Validated, deterministic native Python + Rust composition snapshot."""

    profile_id: str
    bundles: tuple[str, ...]
    services: tuple[NativeServiceSpec, ...]
    topological_order: tuple[str, ...]
    plugin_digests: Mapping[str, str]
    package_digest: str
    composition_digest: str
    profile: dict[str, Any]
    root: Path | None = None
    node_version: str | None = None


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def compute_native_service_digest(spec: NativeServiceSpec) -> str:
    """Deterministic SHA-256 digest of a typed native service specification."""
    payload = {
        "schema": "seraph-native-service.v1",
        "domain": spec.domain,
        "bundle": spec.bundle,
        "dependencies": list(spec.dependencies),
        "pinned": spec.pinned,
        "trust_boundary": spec.trust_boundary.value,
        "provider": spec.provider,
    }
    return hashlib.sha256(_canonical_json(payload).encode("ascii")).hexdigest()


def rust_edge_service_descriptors() -> list[RustEdgeServiceDescriptor]:
    """Build secret-free Tier 2 Rust edge service descriptors from current settings."""
    from config.settings import settings

    mcp_host_configured = bool((settings.mcp_host_url or "").strip())
    daemon_configured = bool((settings.screen_capture_archive_dir or "").strip())
    return [
        RustEdgeServiceDescriptor(
            service_id=RustEdgeServiceKind.MCP_HOST,
            protocol="mcp-http-loopback",
            configured=mcp_host_configured,
            state="configured" if mcp_host_configured else "standby",
        ),
        RustEdgeServiceDescriptor(
            service_id=RustEdgeServiceKind.DAEMON,
            protocol="local-capture-ipc",
            configured=daemon_configured,
            state="configured" if daemon_configured else "standby",
        ),
        RustEdgeServiceDescriptor(
            service_id=RustEdgeServiceKind.PROTOCOL,
            protocol="seraph.protocol.v1",
            configured=True,
            state="available",
        ),
    ]


def validate_service_dag(specs: Sequence[NativeServiceSpec]) -> tuple[str, ...]:
    """Validate naming, trust boundaries, ``seraph-trust`` pins, and acyclicity.

    Returns a deterministic topological boot order where every dependency
    precedes its dependents. Fails closed with ``NativeCompositionError``.
    """
    by_domain: dict[str, NativeServiceSpec] = {}
    for spec in specs:
        if not isinstance(spec.domain, str) or not _SERVICE_DOMAIN_RE.fullmatch(spec.domain):
            raise NativeCompositionError(
                "native_service_name_invalid",
                f"Service domain '{spec.domain}' does not match seraph.<noun>.vN",
            )
        if spec.domain in by_domain:
            raise NativeCompositionError(
                "native_service_duplicate",
                f"Duplicate runtime service domain '{spec.domain}'",
            )
        if spec.trust_boundary is not ServiceTrustBoundary.TRUSTED_RUNTIME_PLUGIN:
            raise NativeCompositionError(
                "native_service_untrusted_boundary",
                f"Service '{spec.domain}' cannot join Tier 1 runtime plugins from boundary '{spec.trust_boundary.value}'",
            )
        expected_pinned = is_pinned_domain(spec.domain)
        if expected_pinned:
            if not spec.pinned or spec.bundle != TRUST_BUNDLE or spec.provider != "python":
                raise NativeCompositionError(
                    "pinned_trust_service_tampered",
                    f"Pinned trust domain '{spec.domain}' cannot be weakened, unpinned, or reassigned",
                )
        elif spec.pinned or spec.bundle == TRUST_BUNDLE:
            raise NativeCompositionError(
                "pinned_trust_service_tampered",
                f"Non-pinned domain '{spec.domain}' cannot claim pinned '{TRUST_BUNDLE}' membership",
            )
        by_domain[spec.domain] = spec

    missing_pinned = sorted(PINNED_DOMAINS - set(by_domain))
    if missing_pinned:
        raise NativeCompositionError(
            "pinned_trust_service_missing",
            f"Pinned seraph-trust domains missing from composition: {', '.join(missing_pinned)}",
        )

    for domain, spec in by_domain.items():
        for dep in spec.dependencies:
            if dep not in by_domain:
                raise NativeCompositionError(
                    "native_service_dependency_missing",
                    f"Service '{domain}' depends on missing service '{dep}'",
                )

    # Deterministic topological sort via iterative Kahn's algorithm (sorted ready queue).
    in_degree: dict[str, int] = {domain: 0 for domain in by_domain}
    dependents: dict[str, list[str]] = {domain: [] for domain in by_domain}
    for domain, spec in by_domain.items():
        unique_deps = sorted(set(spec.dependencies))
        in_degree[domain] = len(unique_deps)
        for dep in unique_deps:
            dependents[dep].append(domain)

    ready = sorted(domain for domain, deg in in_degree.items() if deg == 0)
    ordered: list[str] = []
    while ready:
        current = ready.pop(0)
        ordered.append(current)
        for nxt in sorted(dependents[current]):
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                ready.append(nxt)
                ready.sort()

    if len(ordered) != len(by_domain):
        cyclic = sorted(domain for domain, deg in in_degree.items() if deg > 0)
        raise NativeCompositionError(
            "native_service_dependency_cycle",
            f"Cyclic service dependency detected among: {', '.join(cyclic)}",
        )

    return tuple(ordered)


def default_native_service_specs(bundles: Sequence[str] | None = None) -> tuple[NativeServiceSpec, ...]:
    """Return the reviewed Tier 1 Python service specifications for ``bundles``."""
    selected_bundles: set[str] | None = None
    if bundles is not None:
        selected_bundles = set(bundles)
        if TRUST_BUNDLE not in selected_bundles:
            raise NativeCompositionError(
                "pinned_trust_bundle_missing",
                f"Active bundles must include pinned '{TRUST_BUNDLE}'",
            )
        unknown_bundles = sorted(selected_bundles - set(BUNDLE_NAMES))
        if unknown_bundles:
            raise NativeCompositionError(
                "native_bundle_unknown",
                f"Unknown composition bundle(s): {', '.join(unknown_bundles)}",
            )

    droppable_domains = {
        domain: bundle for bundle, plugins in DROPPABLE_BUNDLES.items() for domain in plugins
    }
    specs: list[NativeServiceSpec] = []
    for domain in DOMAINS:
        bundle = DOMAIN_BUNDLES.get(domain, TRUST_BUNDLE)
        pinned = is_pinned_domain(domain)
        if not pinned and selected_bundles is not None:
            if bundle in OPT_IN_BUNDLES and bundle not in selected_bundles:
                continue
            if domain in droppable_domains and droppable_domains[domain] not in selected_bundles:
                continue
        raw_deps = (*PLUGIN_DEPENDENCIES.get(domain, ()), *_NATIVE_EXTRA_DEPENDENCIES.get(domain, ()))
        deps = tuple(sorted(set(raw_deps)))
        specs.append(
            NativeServiceSpec(
                domain=domain,
                bundle=bundle,
                dependencies=deps,
                pinned=pinned,
                trust_boundary=ServiceTrustBoundary.TRUSTED_RUNTIME_PLUGIN,
                provider="python",
            )
        )
    return tuple(specs)


def _discover_reviewed_connectors_profile() -> tuple[dict[str, Any] | None, Path | None]:
    """Read connector manifest pins from the relocated ``backend/src/runtime_plugins/profile.json``.

    Never imports ``composition.PACKAGE_ROOT`` or requires Node.js / ``runtime/cordis/dist``.
    Absence is non-fatal in native mode so ``runtime/cordis`` can be retired cleanly.
    """
    profile_root = Path(__file__).resolve().parent
    profile_path = profile_root / "profile.json"
    if not profile_path.is_file():
        return None, None
    try:
        raw = json.loads(profile_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, None
    if not isinstance(raw, dict):
        return None, None
    # Return backend/src (not backend/src/runtime_plugins) so connector_facts()
    # resolves relocated manifests at ``connectors/<id>.json`` under backend/src.
    return raw, profile_root.parent


def build_native_composition(
    *,
    profile_id: str | None = None,
    bundles: Sequence[str] | None = None,
    services: Sequence[NativeServiceSpec] | None = None,
) -> NativeReviewedComposition:
    """Validate and digest the active native Python + Rust composition."""
    resolved_bundles: tuple[str, ...]
    if bundles is not None:
        unique_bundles = tuple(sorted(set(bundles)))
        if TRUST_BUNDLE not in unique_bundles:
            raise NativeCompositionError(
                "pinned_trust_bundle_missing",
                f"Active bundles must include pinned '{TRUST_BUNDLE}'",
            )
        resolved_bundles = unique_bundles
    else:
        resolved_bundles = tuple(sorted(b for b in BUNDLE_NAMES if b not in OPT_IN_BUNDLES))

    resolved_profile_id = profile_id or "native-python-rust-v1"
    resolved_services = (
        tuple(services)
        if services is not None
        else default_native_service_specs(bundles=resolved_bundles)
    )
    topological_order = validate_service_dag(resolved_services)
    spec_by_domain = {spec.domain: spec for spec in resolved_services}
    plugin_digests = {
        domain: compute_native_service_digest(spec_by_domain[domain])
        for domain in topological_order
    }

    package_payload = {
        "schema": "seraph-native-package.v1",
        "host_kind": CompositionHostKind.NATIVE_PYTHON_RUST.value,
        "services": [
            {"domain": domain, "digest": plugin_digests[domain]}
            for domain in sorted(plugin_digests)
        ],
    }
    package_digest = hashlib.sha256(_canonical_json(package_payload).encode("ascii")).hexdigest()

    composition_payload = {
        "schema": "seraph-native-composition.v1",
        "host_kind": CompositionHostKind.NATIVE_PYTHON_RUST.value,
        "profile_id": resolved_profile_id,
        "bundles": list(resolved_bundles),
        "topological_order": list(topological_order),
        "plugin_digests": plugin_digests,
        "package_digest": package_digest,
    }
    composition_digest = hashlib.sha256(_canonical_json(composition_payload).encode("ascii")).hexdigest()

    reviewed_profile, root = _discover_reviewed_connectors_profile()
    profile_payload: dict[str, Any] = {
        "profile_id": resolved_profile_id,
        "host_kind": CompositionHostKind.NATIVE_PYTHON_RUST.value,
        "bundles": list(resolved_bundles),
        "plugins": list(reviewed_profile.get("plugins") or ()) if isinstance(reviewed_profile, dict) else [],
    }

    return NativeReviewedComposition(
        profile_id=resolved_profile_id,
        bundles=resolved_bundles,
        services=resolved_services,
        topological_order=topological_order,
        plugin_digests=MappingProxyType(plugin_digests),
        package_digest=package_digest,
        composition_digest=composition_digest,
        profile=profile_payload,
        root=root,
        node_version=None,
    )


class NativeCompositionHost:
    """Pure Python + Rust plugin composition host (ADR-026 D3 / #1622).

    Implements the runtime host contract consumed by ``application.py``,
    ``cutover.py``, ``interfaces.py``, ``lifecycle.py``, ``adapters.py``,
    ``capability_seams.py``, ``coach_seam.py``, ``composition_dump.py``,
    ``worker.py``, and ``managed_serving.py`` with zero Node.js subprocesses.
    """

    host_kind: CompositionHostKind = CompositionHostKind.NATIVE_PYTHON_RUST

    def __init__(
        self,
        *,
        services: Sequence[NativeServiceSpec] | None = None,
        service_dispatch: Any = None,
        native_services: bool = True,
    ) -> None:
        self._custom_services: tuple[NativeServiceSpec, ...] | None = (
            tuple(services) if services is not None else None
        )
        self.service_dispatch: Any = service_dispatch
        self._native_services: bool = native_services
        self._native_inflight: set[str] = set()
        self._native_callback_counts: dict[str, tuple[int, int]] = {}
        self._boot_gen: int = 0
        self._out_seq: int = 0
        self._unresolved: int = 0
        self.node_path: Path | None = None
        self.state: str = NativeHostState.STOPPED.value
        self.reason: str | None = "not_started"
        self.reviewed: NativeReviewedComposition | None = None
        self.boot_nonce: str | None = None
        self.provider_reports_source: Any = None
        self.status_reports_source: Any = None
        self.facade_activation_source: Any = None
        self.on_session_lost: Any = None
        self._plugins: list[dict[str, Any]] = []
        self._provider_reports: dict[str, list[dict[str, Any]]] = {}
        self._facade_activations: dict[str, dict[str, Any]] = {}
        self._readiness_checked_at: int | None = None
        self._declined_reason: str | None = None
        self._boot_sources: tuple[bool, bool] = (False, False)
        self._lifecycle_lock = asyncio.Lock()

    @property
    def host_mode(self) -> str:
        return self.host_kind.value

    @property
    def admitting(self) -> bool:
        return (
            self.state == NativeHostState.READY.value
            and self.reviewed is not None
            and self.boot_nonce is not None
            and self._declined_reason is None
        )

    def rust_edge_services(self) -> list[dict[str, Any]]:
        """Return secret-free descriptors for Tier 2 Rust edge services."""
        return [descriptor.to_dict() for descriptor in rust_edge_service_descriptors()]

    def boot_proof(self, domain: str, composition_digest: str | None = None) -> dict[str, Any] | None:
        """Return a verifiable boot proof for ``domain`` if active on this boot, else ``None``."""
        if not self.admitting or self.reviewed is None or self.boot_nonce is None:
            return None
        plugin = next((item for item in self._plugins if item.get("id") == domain), None)
        if plugin is None or plugin.get("state") != NativeHostState.READY.value:
            return None
        report_required = (
            (self.provider_reports_source is not None or self.status_reports_source is not None)
            and domain in _worker_reported_domains()
        )
        healthy, _ = _evaluate_provider_report(
            self._provider_reports.get(domain),
            required=report_required,
        )
        if not healthy:
            return None
        native_digest = self.reviewed.plugin_digests.get(domain)
        if native_digest is None or plugin.get("digest") != native_digest:
            return None
        if composition_digest is not None:
            accepted = {native_digest}
            if domain in DOMAINS:
                accepted.add(legacy_composition_digest(domain))
            if composition_digest not in accepted:
                return None
        return {
            "runtime_domain": domain,
            "boot_nonce": self.boot_nonce,
            "host_mode": self.host_mode,
            "digest": native_digest,
            "package_digest": self.reviewed.package_digest,
            "composition_digest": self.reviewed.composition_digest,
            "pinned": is_pinned_domain(domain),
        }

    def decline(self, reason: str | None) -> None:
        """Mark management-only decline (or clear it with ``None``)."""
        if self.admitting:
            raise RuntimeError("resource ownership conflict")
        if reason is None:
            self._declined_reason = None
            self.state = NativeHostState.STOPPED.value
            self.reason = "not_started"
            return
        self._declined_reason = reason
        self.state = NativeHostState.BLOCKED.value
        self.reason = reason

    async def _collect_provider_reports(self, *, source: Any = None) -> list[dict[str, Any]]:
        selected = self.provider_reports_source if source is None else source
        if selected is None:
            return []
        try:
            sig = inspect.signature(selected)
            params = list(sig.parameters.values())
            accepts_host = any(
                p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.VAR_POSITIONAL)
                for p in params
            )
            result = selected(self) if accepts_host else selected()
        except (TypeError, ValueError):
            result = selected(self)
        if inspect.isawaitable(result):
            result = await result
        return [dict(item) for item in (result or ()) if isinstance(item, dict)]

    def _apply_provider_reports(
        self,
        reviewed: NativeReviewedComposition,
        reports: list[dict[str, Any]],
        *,
        require_worker_domains: bool = False,
        existing_plugins: Sequence[Mapping[str, Any]] | None = None,
    ) -> tuple[list[dict[str, Any]], list[tuple[str, str]]]:
        """Store provider reports (preserving duplicates) and compute per-domain readiness.

        When ``existing_plugins`` is provided (e.g. ``refresh_status``), any
        plugin whose running digest differs from ``reviewed.plugin_digests``
        fences the host immediately instead of overwriting the recorded digest.
        """
        grouped: dict[str, list[dict[str, Any]]] = {}
        for idx, item in enumerate(reports):
            key = str(item.get("domain") or item.get("provider") or idx)
            grouped.setdefault(key, []).append(item)
        self._provider_reports = grouped

        existing_digests: dict[str, Any] = {}
        if existing_plugins is not None:
            for existing in existing_plugins:
                existing_id = existing.get("id")
                if isinstance(existing_id, str) and existing_id:
                    existing_digests[existing_id] = existing.get("digest")

        required_domains = _worker_reported_domains() if require_worker_domains else frozenset()
        spec_by_domain = {spec.domain: spec for spec in reviewed.services}
        plugins: list[dict[str, Any]] = []
        blocked_pinned: list[tuple[str, str]] = []
        for domain in reviewed.topological_order:
            spec = spec_by_domain[domain]
            expected_digest = reviewed.plugin_digests[domain]
            if domain in existing_digests and existing_digests[domain] != expected_digest:
                mismatch_reason = "native_plugin_digest_mismatch"
                blocked_pinned.append((domain, mismatch_reason))
                plugins.append({
                    "id": domain,
                    "state": NativeHostState.BLOCKED.value,
                    "reason": mismatch_reason,
                    "digest": existing_digests[domain],
                    "bundle": spec.bundle,
                    "pinned": spec.pinned,
                    "provider": spec.provider,
                })
                continue
            healthy, failure_reason = _evaluate_provider_report(
                grouped.get(domain),
                required=domain in required_domains,
            )
            if healthy:
                plugin_state = NativeHostState.READY.value
                plugin_reason: str | None = None
            else:
                plugin_state = NativeHostState.BLOCKED.value
                plugin_reason = failure_reason or "native_provider_unhealthy"
                if spec.pinned:
                    blocked_pinned.append((domain, plugin_reason))
            plugins.append({
                "id": domain,
                "state": plugin_state,
                "reason": plugin_reason,
                "digest": expected_digest,
                "bundle": spec.bundle,
                "pinned": spec.pinned,
                "provider": spec.provider,
            })
        return plugins, blocked_pinned

    async def _start_locked(self) -> dict[str, Any]:
        if self.admitting:
            return self.snapshot()
        if self._declined_reason is not None:
            self.state = NativeHostState.BLOCKED.value
            self.reason = self._declined_reason
            return self.snapshot()

        booted = booted_profile()
        profile_id = f"native:{booted.profile.profile_id}" if booted is not None else "native:local"
        bundles = booted.profile.bundles if booted is not None else None
        try:
            reviewed = build_native_composition(
                profile_id=profile_id,
                bundles=bundles,
                services=self._custom_services,
            )
        except NativeCompositionError as exc:
            self.reviewed = None
            self.boot_nonce = None
            self._plugins = []
            self._provider_reports.clear()
            self._facade_activations.clear()
            self.state = NativeHostState.BLOCKED.value
            self.reason = exc.reason_code
            return self.snapshot()

        # Snapshot sources once per boot before awaiting so a teardown clearing
        # them mid-start cannot admit a boot without its reports/facades.
        from .bridge import ProviderHandshakeDeferred

        reports_source, activation_source = self.provider_reports_source, self.facade_activation_source
        self._boot_sources = (reports_source is not None, activation_source is not None)
        self.boot_nonce = secrets.token_hex(32)
        self.reviewed = reviewed
        if self._native_services and self.service_dispatch is None:
            # Construction has no DB/contact side effects. Resolve the fixed
            # owner only after the reviewed native composition validates.
            from .dispatch import NativeServiceDispatcher

            self.service_dispatch = NativeServiceDispatcher()
        self._boot_gen += 1
        self._native_inflight.clear()
        self._native_callback_counts.clear()
        self._out_seq = 0
        self._unresolved = 0
        try:
            reports = await self._collect_provider_reports(source=reports_source)
        except asyncio.CancelledError:
            self.reviewed = None
            self.boot_nonce = None
            self._boot_sources = (False, False)
            self._plugins = []
            self._provider_reports.clear()
            self._facade_activations.clear()
            self.state = NativeHostState.BLOCKED.value
            self.reason = "native_start_cancelled"
            raise
        except Exception as exc:
            reason = _failure_reason_for(exc, "native_provider_reports_failed")
            self.reviewed = None
            if not isinstance(exc, ProviderHandshakeDeferred):
                self.boot_nonce = None
            self._plugins = []
            self._provider_reports.clear()
            self._facade_activations.clear()
            self.state = NativeHostState.BLOCKED.value
            self.reason = reason
            return self.snapshot()

        self._plugins, blocked_pinned = self._apply_provider_reports(
            reviewed,
            reports,
            require_worker_domains=reports_source is not None,
        )
        self._readiness_checked_at = int(get_clock().time() * 1000)
        if blocked_pinned:
            self.boot_nonce = None
            self._facade_activations.clear()
            self.state = NativeHostState.BLOCKED.value
            self.reason = blocked_pinned[0][1]
            return self.snapshot()

        self.state = NativeHostState.READY.value
        self.reason = None

        if activation_source is not None:
            try:
                activated = activation_source(self)
                if inspect.isawaitable(activated):
                    await activated
            except asyncio.CancelledError:
                self.reviewed = None
                self.boot_nonce = None
                self._boot_sources = (False, False)
                self._plugins = [
                    {**item, "state": NativeHostState.BLOCKED.value, "reason": "native_start_cancelled"}
                    for item in self._plugins
                ]
                self._provider_reports.clear()
                self._facade_activations.clear()
                self.state = NativeHostState.BLOCKED.value
                self.reason = "native_start_cancelled"
                raise
            except Exception as exc:
                reason = _failure_reason_for(exc, "native_facade_activation_failed")
                self.reviewed = None
                if not isinstance(exc, ProviderHandshakeDeferred):
                    self.boot_nonce = None
                self._plugins = [
                    {**item, "state": NativeHostState.BLOCKED.value, "reason": reason}
                    for item in self._plugins
                ]
                self._provider_reports.clear()
                self._facade_activations.clear()
                self.state = NativeHostState.BLOCKED.value
                self.reason = reason
                return self.snapshot()

        return self.snapshot()

    async def _stop_locked(self) -> None:
        self.state = NativeHostState.QUIESCING.value
        self.boot_nonce = None
        self._boot_gen += 1
        self._native_inflight.clear()
        self._native_callback_counts.clear()
        self._out_seq = 0
        self._unresolved = 0
        self._facade_activations.clear()
        self._provider_reports.clear()
        self._plugins = [{**item, "state": NativeHostState.STOPPED.value, "reason": None} for item in self._plugins]
        self.reviewed = None
        self._declined_reason = None
        self._boot_sources = (False, False)
        self._readiness_checked_at = None
        self.state = NativeHostState.STOPPED.value
        self.reason = None

    async def start(self) -> dict[str, Any]:
        """Validate the native service DAG, bind digests, and begin admitting work."""
        async with self._lifecycle_lock:
            return await self._start_locked()

    async def request_service(
        self,
        method: str,
        payload: dict[str, Any],
        *,
        original_scope: Any,
    ) -> dict[str, Any]:
        """Execute an already captured original native invocation in-process (zero Node subprocess)."""
        from .bridge import HostBlocked, _callback_budget
        from .contracts import blocked, validate_request, validate_result
        from .dispatch import BLOCKED_METHODS, CalledServiceInvocation, OriginalServiceInvocation
        from .ownership import RuntimeCompositionBinding
        from .protocol import MAX_PENDING, ProtocolError, rpc_deadline

        validate_request(method, payload)
        if not self.admitting or self.reviewed is None or self.boot_nonce is None or self.service_dispatch is None:
            raise HostBlocked("native_services_unavailable")
        if (
            type(original_scope) is not OriginalServiceInvocation
            or type(original_scope.binding) is not RuntimeCompositionBinding
            or not original_scope.binding.allows(method)
        ):
            raise HostBlocked("native_original_scope_missing_or_method_changed")
        witness = original_scope.witness
        if not isinstance(witness, Mapping):
            raise HostBlocked("native_original_scope_missing_or_method_changed")
        key = witness.get("invocation_ref")
        if not isinstance(key, str) or not key:
            raise HostBlocked("native_original_scope_missing_or_method_changed")
        if (
            original_scope.host_boot_nonce != self.boot_nonce
            or witness.get("host_boot_nonce") != self.boot_nonce
            or witness.get("package_digest") != self.reviewed.package_digest
            or witness.get("host_composition_digest") != self.reviewed.composition_digest
        ):
            raise HostBlocked("native_original_host_changed")
        if self._unresolved >= MAX_PENDING:
            raise HostBlocked("rpc_capacity_exhausted")
        if key in self._native_inflight:
            raise HostBlocked("native_original_scope_already_pending")
        now = int(get_clock().time() * 1000)
        if type(original_scope.deadline_at) is not int or original_scope.deadline_at <= now:
            raise HostBlocked("deadline_expired")
        try:
            deadline = rpc_deadline(method, now=now, original_deadline=original_scope.deadline_at)
        except ProtocolError as error:
            raise HostBlocked(str(error)) from error
        if method in BLOCKED_METHODS:
            # Do not consume or evict callback budget for unexecuted blocked short-circuits.
            return validate_result(method, blocked(BLOCKED_METHODS[method]))
        expired = [
            tracked_key
            for tracked_key, (_count, tracked_deadline) in self._native_callback_counts.items()
            if tracked_deadline <= now and tracked_key not in self._native_inflight
        ]
        for tracked_key in expired:
            del self._native_callback_counts[tracked_key]
        budget = _callback_budget(original_scope)
        prior_callbacks, _prior_deadline = self._native_callback_counts.get(
            key, (0, original_scope.deadline_at)
        )
        if prior_callbacks >= budget:
            raise HostBlocked("native_callback_budget_exceeded")
        if (
            key not in self._native_callback_counts
            and len(self._native_callback_counts) >= _MAX_CALLBACK_TRACKED_INVOCATIONS
        ):
            raise HostBlocked("rpc_capacity_exhausted")

        original_boot = self.boot_nonce
        boot_gen = self._boot_gen
        composition_epoch = original_scope.binding.epoch_for(method)
        self._native_inflight.add(key)
        self._native_callback_counts[key] = (prior_callbacks + 1, original_scope.deadline_at)
        self._unresolved += 1
        try:
            self._out_seq += 1
            seq = self._out_seq
            request_id = f"native-{seq}"
            frame = {
                "protocol": 1,
                "boot_nonce": original_boot,
                "request_id": request_id,
                "seq": seq,
                "kind": "request",
                "method": method,
                "invocation_ref": key,
                "composition_epoch": composition_epoch,
                "composition_digest": self.reviewed.composition_digest,
                "package_digest": self.reviewed.package_digest,
                "deadline_at": deadline,
                "payload": payload,
            }
            called_scope = CalledServiceInvocation(
                original_scope,
                method,
                composition_epoch,
                deadline,
                request_id,
                original_boot,
            )
            remaining = max(0.0, (deadline - int(get_clock().time() * 1000)) / 1000)
            try:
                async with get_clock().timeout(remaining):
                    result = await self.service_dispatch.dispatch(frame, called_scope=called_scope)
            except TimeoutError as exc:
                raise HostBlocked("deadline_expired") from exc
            if self.boot_nonce != original_boot or not self.admitting or self.reviewed is None:
                raise HostBlocked("boot_changed_or_admission_closed")
            if int(get_clock().time() * 1000) >= deadline:
                raise HostBlocked("deadline_expired")
            return validate_result(method, result)
        finally:
            if self._boot_gen == boot_gen:
                self._unresolved -= 1
                self._native_inflight.discard(key)

    async def activate_facade(self, request: dict[str, Any]) -> dict[str, Any]:
        """Acknowledge facade activation for a composed domain on this native boot."""
        domain = str(request.get("domain") or "")
        if not self.admitting or self.reviewed is None:
            return {"state": "refused", "plugin_digest": None, "reason_code": "host_not_admitting"}
        digest = self.reviewed.plugin_digests.get(domain)
        if digest is None:
            return {"state": "refused", "plugin_digest": None, "reason_code": "facade_not_composed"}
        self._facade_activations[domain] = {
            "domain": domain,
            "epoch": request.get("epoch"),
            "digest": digest,
        }
        return {"state": "activated", "plugin_digest": digest, "reason_code": None}

    async def deactivate_facade(self, domain: str, epoch: int, reason_code: str) -> None:
        """Record facade deactivation cleanly in-process."""
        _ = (epoch, reason_code)
        self._facade_activations.pop(domain, None)

    async def restart_deferred(self, boot_nonce: str | None, *, may_start: Any = None) -> bool:
        """Atomically restart after a deferred maintenance window if ``boot_nonce`` matches."""
        from .bridge import PROVIDER_HANDSHAKE_DEFERRED

        async with self._lifecycle_lock:
            if boot_nonce is None or self.boot_nonce is None or boot_nonce != self.boot_nonce:
                return False
            if self.state != NativeHostState.BLOCKED.value or self.reason != PROVIDER_HANDSHAKE_DEFERRED:
                return False
            if self._boot_sources != (
                self.provider_reports_source is not None,
                self.facade_activation_source is not None,
            ):
                return False
            if may_start is not None and not may_start():
                return False
            await self._stop_locked()
            await self._start_locked()
            return self.admitting

    async def stop(self) -> None:
        """Quiesce and cleanly dispose all native host state with zero leaked resources."""
        async with self._lifecycle_lock:
            await self._stop_locked()

    async def refresh_status(self, *, deadline_at: int | None = None) -> dict[str, Any]:
        """Re-collect provider reports without mutating or deferring handshakes and return a fresh snapshot."""
        _ = deadline_at
        original_boot = self.boot_nonce
        original_reviewed = self.reviewed
        source = (
            self.status_reports_source
            if self.status_reports_source is not None
            else self.provider_reports_source
        )
        if original_reviewed is None or original_boot is None or self._declined_reason is not None:
            return self.snapshot()
        try:
            reports = await self._collect_provider_reports(source=source)
        except Exception as exc:
            failure = _failure_reason_for(exc, "native_provider_reports_failed")
            async with self._lifecycle_lock:
                if (
                    self.boot_nonce != original_boot
                    or self.reviewed is not original_reviewed
                    or self._declined_reason is not None
                ):
                    return self.snapshot()
                self._provider_reports.clear()
                self._plugins = [
                    {**item, "state": NativeHostState.BLOCKED.value, "reason": failure}
                    for item in self._plugins
                ]
                self.state = NativeHostState.BLOCKED.value
                self.reason = failure
                self._readiness_checked_at = int(get_clock().time() * 1000)
                return self.snapshot()
        async with self._lifecycle_lock:
            if (
                self.boot_nonce != original_boot
                or self.reviewed is not original_reviewed
                or self._declined_reason is not None
            ):
                return self.snapshot()
            self._plugins, blocked_pinned = self._apply_provider_reports(
                original_reviewed,
                reports,
                require_worker_domains=source is not None,
                existing_plugins=self._plugins,
            )
            if blocked_pinned:
                self.state = NativeHostState.BLOCKED.value
                self.reason = blocked_pinned[0][1]
            else:
                self.state = NativeHostState.READY.value
                self.reason = None
            self._readiness_checked_at = int(get_clock().time() * 1000)
            return self.snapshot()

    async def check_readiness(self) -> dict[str, Any]:
        """Refresh readiness timestamp and return current verified snapshot."""
        return await self.refresh_status()

    def _native_service_snapshot(self) -> dict[str, Any]:
        """Fixed service inventory snapshot matching ``CordisHost`` contract."""
        from .contracts import SERVICE_METHODS

        supported = sorted(getattr(self.service_dispatch, "supported_methods", ()))
        if self.service_dispatch is None and self._native_services:
            from .dispatch import SUPPORTED_METHODS

            supported = sorted(SUPPORTED_METHODS)
        return {
            "state": "partial" if supported and self.admitting else "blocked",
            "supported_methods": supported,
            "blocked_methods": sorted(SERVICE_METHODS - set(supported)),
            "transient_failures": getattr(self.service_dispatch, "transient_failures", 0),
            "last_transient_reason": getattr(self.service_dispatch, "last_transient_reason", None),
        }

    def snapshot(self) -> dict[str, Any]:
        """Return a secret-free diagnostic snapshot of this native composition host."""
        readiness_state = (
            "verified"
            if self.admitting
            else (NativeHostState.BLOCKED.value if self.state == NativeHostState.BLOCKED.value else "unknown")
        )
        cleanup_state = (
            "pending"
            if self.admitting
            else ("clean" if self.state == NativeHostState.STOPPED.value and self.reason is None else "not_started")
        )
        return {
            "runtime_role": "native_composition_host",
            "composition_host": self.host_kind.value,
            "node_cordis_retired": True,
            "state": self.state,
            "reason": self.reason,
            "recovery": None if self.admitting else (
                f"Resolve native composition failure ({self.reason}) and restart Seraph."
                if self.state == NativeHostState.BLOCKED.value and self.reason
                else None
            ),
            "native_services": self._native_service_snapshot(),
            "readiness": {"state": readiness_state, "checked_at": self._readiness_checked_at},
            "profile_id": self.reviewed.profile_id if self.reviewed is not None else None,
            "cordis_version": None,
            "node_version": None,
            "composition_digest": self.reviewed.composition_digest if self.reviewed is not None else None,
            "package_digest": self.reviewed.package_digest if self.reviewed is not None else None,
            "plugins": [
                dict(plugin)
                if (self.state != NativeHostState.BLOCKED.value or plugin.get("state") == NativeHostState.BLOCKED.value)
                else {**plugin, "state": NativeHostState.BLOCKED.value, "reason": plugin.get("reason") or self.reason}
                for plugin in self._plugins
            ],
            "rust_edge_services": self.rust_edge_services(),
            "cleanup": {
                "state": cleanup_state,
                "process_reaped": True,
                "resources_remaining": 0,
                "cordis_disposal": "retired",
            },
        }


native_host = NativeCompositionHost()

__all__ = [
    "CompositionHostKind",
    "NativeCompositionError",
    "NativeCompositionHost",
    "NativeHostState",
    "NativeReviewedComposition",
    "NativeServiceSpec",
    "RustEdgeServiceDescriptor",
    "RustEdgeServiceKind",
    "ServiceTrustBoundary",
    "build_native_composition",
    "compute_native_service_digest",
    "default_native_service_specs",
    "native_host",
    "rust_edge_service_descriptors",
    "validate_service_dag",
]
