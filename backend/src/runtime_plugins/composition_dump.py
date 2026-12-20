"""Read-only, secret-free composition dump (ADR-036 §6, #1198).

The dump shows the composition as currently known: the declared bundles with
their runtime domains, each domain's owner row (owner, epoch, state, owner
digest), the reviewed Cordis provider digest and, for the live dump, the
plugin state the running child reports; which domains and trust services are
pinned; the validated named profile (ADR-036 §6, #1204) with the bundles it
selects; the effective patch rows its layers set; and (#1206) the patch-row
catalogue with each row's env base layer stage and source; and (#1309) the
composed connector providers: id, manifest digest, whether it is enabled and
which layer set that, and the manifest's capability ids, scopes and data
classes. Never a connection id, account, vault key or token.

It is built only from an allow-list of non-secret fields: reason codes,
digests, epochs and fixed names. It never reads the vault or any credential;
the only environment facts are the booted profile's record of whether each
catalogued boolean row flag was set (the offline dump reads none). ``live_composition_dump`` serves
``/api/runtime/status`` and ``/api/runtime/composition/dump``;
``offline_composition_dump`` serves ``./manage.sh -e dev composition dump``,
which opens the workspace database read-only and never starts the child.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sqlite3
import sys
from types import SimpleNamespace
from typing import Any

from .profiles import OPT_IN_BUNDLES, OPT_IN_ROWS, BUNDLES, PATCH_ROWS, ComposedProfile, CompositionProfileInvalid, booted_profile, compose_profile, load_operator_patch
from .trust import PINNED_DOMAINS, TRUST_BUNDLE, TRUST_SERVICES, is_pinned_domain

DUMP_SCHEMA = "seraph-composition-dump.v1"
_CODE = re.compile(r"[A-Za-z0-9_.:-]{1,96}\Z")
_SHA = re.compile(r"[a-f0-9]{64}\Z")
_ROW_FIELDS = ("runtime_domain", "owner_kind", "epoch", "composition_digest", "state")
# OAuth scope names are reviewed manifest text (URLs or colon names), never credentials.
_SCOPE = re.compile(r"[A-Za-z0-9_.:/#+-]{1,256}\Z")


def _scope(value: Any) -> str:
    return value if type(value) is str and _SCOPE.fullmatch(value) else "redacted"


def connector_facts(profile: dict[str, Any] | None, root: Path) -> list[dict[str, Any]] | None:
    """#1309: the composed connector providers from a validated reviewed profile; None when it is unknown.

    The manifest is re-read here, so its digest is compared with the pinned
    one again: a file changed since boot shows as ``changed`` and none of its
    names are shown.
    """
    if profile is None:
        return None
    from src.connectors.manifest import (CONNECTOR_PROVIDERS, MAX_MANIFEST_BYTES, ConnectorManifestInvalid,
                                         load_manifest, manifest_digest)
    from .composition import CONNECTORS_PLUGIN
    spec = next((item for item in profile.get("plugins") or () if item.get("id") == CONNECTORS_PLUGIN), None)
    if spec is None:
        return []
    facts = []
    for connector_id, digest in sorted(spec["config"]["providers"].items()):
        entry = CONNECTOR_PROVIDERS.get(connector_id)
        summary, state = None, "missing"
        if entry is not None:
            try:
                data = (root / entry.manifest_path).read_bytes()[:MAX_MANIFEST_BYTES + 1]
            except OSError:
                data = None
            if data is not None and manifest_digest(data) != digest:
                state = "changed"
            elif data is not None:
                try:
                    summary, state = load_manifest(data, connector_id=connector_id).summary(), "valid"
                except ConnectorManifestInvalid:
                    state = "invalid"
        facts.append({"connector_id": connector_id, "manifest_digest": digest, "manifest_state": state,
                      "default_enabled": bool(entry is not None and entry.default_enabled), "manifest": summary})
    return facts


def _connectors_payload(facts: list[dict[str, Any]] | None,
                        profile: ComposedProfile | CompositionProfileInvalid | None) -> dict[str, Any]:
    if facts is None:
        return {"read": False, "providers": []}
    from .profiles import connector_row_id
    providers = []
    for item in facts:
        row_id = connector_row_id(item["connector_id"])
        enabled, layer = item["default_enabled"], "default"
        if isinstance(profile, ComposedProfile):
            for applied_id, value, applied_layer in profile.applied:
                if applied_id == row_id:
                    enabled, layer = bool(value), applied_layer
        manifest = item["manifest"] or {}
        providers.append({
            "connector_id": _code(item["connector_id"]),
            "manifest_digest": _digest(item["manifest_digest"]),
            "manifest_state": _code(item["manifest_state"]),
            "enabled": enabled, "enabled_by": layer,
            "row_id": row_id if _code(item["connector_id"]) == item["connector_id"] else "redacted",
            "capabilities": [_code(value) for value in manifest.get("capabilities", ())],
            "scopes": [_scope(value) for value in manifest.get("scopes", ())],
            "data_classes": [_code(value) for value in manifest.get("data_classes", ())],
        })
    return {"read": True, "providers": providers}


def _code(value: Any) -> str | None:
    """A reason or state code, or ``None``; never free text."""
    if value is None:
        return None
    return value if type(value) is str and _CODE.fullmatch(value) else "redacted"


def _digest(value: Any) -> str | None:
    return value if type(value) is str and _SHA.fullmatch(value) else None


def _profile_payload(profile: ComposedProfile | CompositionProfileInvalid | None) -> dict[str, Any] | None:
    if profile is None:
        return None
    if isinstance(profile, CompositionProfileInvalid):
        # Only a catalogued row id is echoed; free text from the operator's patch file never is.
        row_id = profile.row_id if profile.row_id in PATCH_ROWS or profile.row_id in OPT_IN_ROWS else (None if profile.row_id is None else "redacted")
        return {"state": "invalid", "reason": _code(profile.reason), "row_id": row_id}
    return profile.payload()


def _rust_edge_services_payload(raw_services: Any) -> list[dict[str, Any]]:
    """Secret-free allow-listed projection of Tier 2 Rust edge services (#1622)."""
    if not isinstance(raw_services, list):
        return []
    result: list[dict[str, Any]] = []
    for item in raw_services:
        if not isinstance(item, dict):
            continue
        result.append({
            "service_id": _code(item.get("service_id")),
            "tier": _code(item.get("tier")),
            "trust_boundary": _code(item.get("trust_boundary")),
            "authority_owner": _code(item.get("authority_owner")),
            "canonical_store_owner": bool(item.get("canonical_store_owner", False)),
            "protocol": _code(item.get("protocol")),
            "configured": bool(item.get("configured", False)),
            "state": _code(item.get("state")),
        })
    return result


def build_composition_dump(rows: dict[str, Any] | None, *, inventory_state: str, inventory_reason: str | None,
                           cordis: dict[str, Any], plugins: dict[str, dict[str, Any]] | None,
                           source: str,
                           profile: ComposedProfile | CompositionProfileInvalid | None = None) -> dict[str, Any]:
    """Assemble the dump from owner rows and composition host facts; only allow-listed fields pass."""
    provider_digests = cordis.get("plugin_digests") or {}
    composition_host = _code(cordis.get("composition_host")) or "cordis_legacy"
    node_cordis_retired = bool(cordis.get("node_cordis_retired", False))
    rust_edge_services = _rust_edge_services_payload(cordis.get("rust_edge_services"))
    selected = set(profile.profile.bundles) if isinstance(profile, ComposedProfile) else None
    bundles = []
    for item in BUNDLES:
        bundle = item.name
        domains = []
        for domain in item.domains:
            row = (rows or {}).get(domain)
            plugin = None if plugins is None else plugins.get(domain)
            domains.append({
                "runtime_domain": domain,
                "pinned": is_pinned_domain(domain),
                "owner_kind": _code(getattr(row, "owner_kind", None)),
                "epoch": row.epoch if row is not None and type(row.epoch) is int else None,
                "state": _code(row.state) if row is not None else ("missing" if rows else None),
                "owner_digest": _digest(getattr(row, "composition_digest", None)),
                # Where the implementation runs (#1208, D2): never part of the owner.
                "provider": _code(getattr(row, "provider", None)) if row is not None else None,
                "provider_digest": _digest(provider_digests.get(domain)),
                "cordis_plugin": None if plugin is None else {
                    "state": _code(plugin.get("state")), "reason": _code(plugin.get("reason")),
                    "digest": _digest(plugin.get("digest"))},
            })
        status = "declared" if selected is None else ("selected" if bundle in selected else "not_selected")
        row_id = OPT_IN_BUNDLES.get(bundle)
        entry = {"bundle": bundle, "kind": item.kind, "pinned": bundle == TRUST_BUNDLE,
                 "status": status, "domains": domains}
        if row_id is not None:
            explicitly_set, enabled = profile.value(row_id) if isinstance(profile, ComposedProfile) else (False, None)
            entry["status"] = "selected" if enabled is True else "not_selected"
            entry["opt_in"] = {"row_id": row_id, "enabled": enabled is True,
                               "source": "operator" if explicitly_set else "default"}
        bundles.append(entry)
    return {
        "schema": DUMP_SCHEMA,
        "source": source,
        "composition_host": composition_host,
        "node_cordis_retired": node_cordis_retired,
        "rust_edge_services": rust_edge_services,
        "kernel": {"composition_host": composition_host,
                   "node_cordis_retired": node_cordis_retired,
                   "cordis_version": _code(cordis.get("cordis_version")),
                   "profile_id": _code(cordis.get("profile_id")),
                   "state": _code(cordis.get("state")), "reason": _code(cordis.get("reason")),
                   "package_digest": _digest(cordis.get("package_digest")),
                   "composition_digest": _digest(cordis.get("composition_digest"))},
        "inventory": {"state": inventory_state, "reason": _code(inventory_reason)},
        "bundles": bundles,
        "pinned_domains": sorted(PINNED_DOMAINS),
        "trust_services": [service.payload() for service in TRUST_SERVICES],
        # ADR-036 §6 (#1204): the validated profile and the rows its patch layers set.
        "profile": _profile_payload(profile),
        "effective_patch": profile.effective_patch if isinstance(profile, ComposedProfile) else [],
        # #1206: each catalogued row's env base layer: its removal stage and
        # whether the environment, a patch or the default supplies it. Booleans
        # and fixed names only; the offline dump never reads the environment.
        "patch_rows": [row.payload() for row in PATCH_ROWS.values()],
        "env_base_layer": (profile.env_base_payload() if isinstance(profile, ComposedProfile)
                           else {"read": False, "rows": []}),
        # #1309: composed connector providers; fixed names and digests only.
        "connectors": _connectors_payload(cordis.get("connectors"), profile),
    }


def _checked_rows(raw_rows) -> tuple[dict[str, Any] | None, str, str | None]:
    from .ownership import DOMAINS, CompositionBindingError, _checked_row
    rows: dict[str, Any] = {}
    try:
        for row in raw_rows:
            if row.runtime_domain not in DOMAINS or row.runtime_domain in rows:
                raise CompositionBindingError("composition_inventory_invalid")
            _checked_row(row)
            rows[row.runtime_domain] = row
    except CompositionBindingError as exc:
        return None, "invalid", exc.reason_code
    return rows, ("ok" if rows else "unseeded"), None


def _resolve_live_host(host: Any) -> Any:
    """Resolve the active live composition host using the single ``select_composition_host`` contract."""
    if getattr(host, "host_mode", None) == "native_python_rust":
        return host
    from .bridge import select_composition_host

    return select_composition_host(override=host)


def _cordis_facts(host) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    effective_host = _resolve_live_host(host)
    if getattr(effective_host, "host_mode", None) == "native_python_rust":
        snapshot = effective_host.snapshot()
        reviewed = getattr(effective_host, "reviewed", None)
        reviewed_root = getattr(reviewed, "root", None)
        facts: dict[str, Any] = {
            "composition_host": "native_python_rust",
            "node_cordis_retired": True,
            "cordis_version": None,
            "profile_id": snapshot.get("profile_id"),
            "state": snapshot.get("state"),
            "reason": snapshot.get("reason"),
            "package_digest": snapshot.get("package_digest"),
            "composition_digest": snapshot.get("composition_digest"),
            "plugin_digests": dict(getattr(reviewed, "plugin_digests", None) or {}),
            "connectors": (None if reviewed_root is None
                           else connector_facts(getattr(reviewed, "profile", None), reviewed_root)),
            "rust_edge_services": snapshot.get("rust_edge_services") or [],
        }
        native_plugins: dict[str, dict[str, Any]] = {
            item_id: item
            for item in snapshot.get("plugins") or ()
            if isinstance(item, dict) and isinstance((item_id := item.get("id")), str)
        }
        return facts, native_plugins
    from .composition import CORDIS_VERSION
    snapshot = effective_host.snapshot()
    reviewed = getattr(effective_host, "reviewed", None)
    facts = {"composition_host": "cordis_legacy",
             "node_cordis_retired": False,
             "cordis_version": CORDIS_VERSION, "profile_id": snapshot.get("profile_id"),
             "state": snapshot.get("state"), "reason": snapshot.get("reason"),
             "package_digest": snapshot.get("package_digest"),
             "composition_digest": snapshot.get("composition_digest"),
             "plugin_digests": dict(getattr(reviewed, "plugin_digests", None) or {}),
             "connectors": (None if getattr(reviewed, "root", None) is None
                            else connector_facts(getattr(reviewed, "profile", None), reviewed.root)),
             "rust_edge_services": []}
    plugins = {item.get("id"): item for item in snapshot.get("plugins") or () if isinstance(item, dict)}
    return facts, plugins


async def live_composition_dump(host) -> dict[str, Any]:
    """The booted tree: current owner rows and this process's Cordis host."""
    from sqlalchemy import select
    from src.db.engine import get_session
    from src.db.models import RuntimeCompositionState
    try:
        facts, plugins = _cordis_facts(host)
    except Exception:  # noqa: BLE001 - a failing host snapshot is reported, never a 500 (#1201)
        from .composition import CORDIS_VERSION
        facts, plugins = ({"cordis_version": CORDIS_VERSION, "state": "unavailable",
                           "reason": "cordis_snapshot_unavailable"}, {})
    try:
        async with get_session() as db:
            raw = list((await db.execute(select(RuntimeCompositionState)
                                         .execution_options(populate_existing=True))).scalars())
        rows, state, reason = _checked_rows(raw)
    except Exception:  # noqa: BLE001 - the dump reports the gap, never fails status
        rows, state, reason = None, "unavailable", "composition_inventory_unavailable"
    return build_composition_dump(rows, inventory_state=state, inventory_reason=reason, cordis=facts,
                                  plugins=plugins, source="live", profile=booted_profile())


def offline_profile(workspace: Path, *, requested: str | None,
                    deployment_environment: str) -> ComposedProfile | CompositionProfileInvalid:
    """The profile this workspace would boot with, validated exactly as boot validates it."""
    try:
        # Offline the dump never reads the no-login switch; production refuses it at startup.
        return compose_profile(requested, deployment_environment=deployment_environment, local_no_login=False,
                               operator_patch=load_operator_patch(workspace))
    except CompositionProfileInvalid as exc:
        return exc


def offline_composition_dump(workspace: Path, *, node_path: Path | None = None, profile: str | None = None,
                             deployment_environment: str = "development",
                             composition_mode: str | None = None) -> dict[str, Any]:
    """The same dump from a stopped or running workspace, opened read-only; no child is started."""
    from config.settings import RuntimeCompositionMode, settings
    from .composition import CORDIS_VERSION, CompositionBlocked, reviewed_composition, scoped_composition
    from .native_host import NativeCompositionError, build_native_composition, rust_edge_service_descriptors
    database = workspace / "seraph.db"
    rows: dict[str, Any] | None = None
    if not database.is_file():
        state, reason = "unavailable", "workspace_database_missing"
    else:
        try:
            connection = sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)
            try:
                # A pre-#1208 database has no provider column; its rows read as the reviewed default.
                columns = {item[1] for item in connection.execute("PRAGMA table_info(runtime_composition_states)")}
                fields = (*_ROW_FIELDS, "recovery_receipt_ref", *(("provider",) if "provider" in columns else ()))
                raw = [SimpleNamespace(**dict(zip(fields, item)))
                       for item in connection.execute(
                           f"SELECT {', '.join(fields)} FROM runtime_composition_states")]
            finally:
                connection.close()
            rows, state, reason = _checked_rows(raw)
        except sqlite3.Error:
            state, reason = "unavailable", "composition_inventory_unavailable"
    selected = offline_profile(workspace, requested=profile, deployment_environment=deployment_environment)
    resolved_mode = (
        RuntimeCompositionMode.CORDIS_LEGACY.value
        if node_path is not None
        else (composition_mode or settings.runtime_composition_mode.value)
    )
    if resolved_mode == RuntimeCompositionMode.NATIVE.value:
        facts: dict[str, Any] = {
            "composition_host": "native_python_rust",
            "node_cordis_retired": True,
            "cordis_version": None,
            "rust_edge_services": [item.to_dict() for item in rust_edge_service_descriptors()],
        }
        try:
            native_profile_id = (
                f"native:{selected.profile.profile_id}"
                if isinstance(selected, ComposedProfile)
                else "native:local"
            )
            native_bundles = selected.profile.bundles if isinstance(selected, ComposedProfile) else None
            native_reviewed = build_native_composition(profile_id=native_profile_id, bundles=native_bundles)
            facts.update(
                profile_id=native_reviewed.profile_id,
                state="available",
                reason=None,
                package_digest=native_reviewed.package_digest,
                composition_digest=native_reviewed.composition_digest,
                plugin_digests=dict(native_reviewed.plugin_digests),
                connectors=(
                    None if native_reviewed.root is None
                    else connector_facts(native_reviewed.profile, native_reviewed.root)
                ),
            )
        except NativeCompositionError as exc:
            facts.update(state="blocked", reason=exc.reason_code)
    else:
        facts = {
            "composition_host": "cordis_legacy",
            "node_cordis_retired": False,
            "cordis_version": CORDIS_VERSION,
            "rust_edge_services": [],
        }
        try:
            # Scoped like the running child (#1210); an invalid profile starts nothing, so it scopes nothing.
            reviewed = scoped_composition(reviewed_composition(node_path=node_path), selected.profile.bundles
                                          if isinstance(selected, ComposedProfile) else None)
            facts.update(profile_id=reviewed.profile["profile_id"], state="available", reason=None,
                         package_digest=reviewed.package_digest, composition_digest=reviewed.composition_digest,
                         plugin_digests=dict(reviewed.plugin_digests or {}),
                         connectors=connector_facts(reviewed.profile, reviewed.root))
        except CompositionBlocked as exc:
            facts.update(state="blocked", reason=exc.reason)
    return build_composition_dump(rows, inventory_state=state, inventory_reason=reason, cordis=facts,
                                  plugins=None, source="offline",
                                  profile=selected)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Print the read-only, secret-free composition dump.")
    parser.add_argument("command", nargs="?", default="dump", choices=("dump",))
    parser.add_argument("--dump-config", action="store_true",
                        help="alias for printing the read-only native composition dump")
    parser.add_argument("--workspace", type=Path, required=True, help="workspace directory holding seraph.db")
    parser.add_argument("--node", type=Path, help="explicit reviewed Node executable for the legacy Cordis check")
    parser.add_argument("--mode", choices=("native", "cordis_legacy"), default=None,
                        help="runtime composition host mode (defaults to SERAPH_RUNTIME_COMPOSITION_MODE / native)")
    parser.add_argument("--profile", default="", help="COMPOSITION_PROFILE as the launcher reads it (empty derives it)")
    parser.add_argument("--deployment-environment", default="development",
                        help="DEPLOYMENT_ENVIRONMENT as the launcher reads it")
    args = parser.parse_args(argv)
    if not args.workspace.is_absolute() or (args.node is not None and not args.node.is_absolute()):
        parser.error("--workspace and --node must be absolute paths")
    dump = offline_composition_dump(args.workspace, node_path=args.node, profile=args.profile,
                                    deployment_environment=args.deployment_environment,
                                    composition_mode=args.mode)
    print(json.dumps(dump, indent=2, sort_keys=True))
    # A partially seeded inventory decodes, but its missing domains fail the dump (#1201).
    complete = all(domain["state"] != "missing" for bundle in dump["bundles"] for domain in bundle["domains"])
    return 0 if dump["inventory"]["state"] == "ok" and complete and dump["profile"]["state"] == "valid" else 1


if __name__ == "__main__":
    sys.exit(main())
