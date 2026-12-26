"""Presence surface, imported reach, and source adapter helpers for the Observer API."""

from typing import Any

_IMPORTED_REACH_FAMILY_DEFS: tuple[tuple[str, str], ...] = (
    ("toolset_presets", "toolsets"),
    ("context_packs", "context packs"),
    ("browser_providers", "browser providers"),
    ("automation_triggers", "automation triggers"),
    ("messaging_connectors", "messaging"),
    ("speech_profiles", "speech"),
    ("node_adapters", "node adapters"),
    ("canvas_outputs", "canvas outputs"),
    ("workflow_runtimes", "workflow runtimes"),
    ("channel_adapters", "channel adapters"),
    ("observer_definitions", "observer sources"),
)

_PRESENCE_CONTRIBUTION_TYPES = {
    "browser_providers",
    "channel_adapters",
    "messaging_connectors",
    "node_adapters",
    "observer_definitions",
}


def _extension_contribution_active(contribution: dict[str, Any]) -> bool:
    health = contribution.get("health")
    health_state = health.get("state") if isinstance(health, dict) else ""
    status = str(contribution.get("status") or health_state or "").strip().lower()
    if contribution.get("loaded") is False:
        return False
    if contribution.get("enabled") is False:
        return False
    if isinstance(health, dict):
        if health.get("enabled") is False:
            return False
        if health.get("configured") is False:
            return False
    if contribution.get("configured") is False:
        return False
    return status not in {
        "planned",
        "requires_config",
        "invalid",
        "invalid_config",
        "overridden",
        "disabled",
        "unloaded",
    }


def _observer_imported_reach_payload() -> dict[str, Any]:
    from src.extensions.lifecycle import list_extensions

    payload = list_extensions()
    extensions = [
        item
        for item in payload.get("extensions", [])
        if isinstance(item, dict)
    ]
    families: list[dict[str, Any]] = []

    for family_type, label in _IMPORTED_REACH_FAMILY_DEFS:
        entries: list[dict[str, Any]] = []
        for extension in extensions:
            contributions = extension.get("contributions")
            if not isinstance(contributions, list):
                continue
            for contribution in contributions:
                if not isinstance(contribution, dict):
                    continue
                if str(contribution.get("type") or "") != family_type:
                    continue
                entries.append(
                    {
                        "package_label": str(extension.get("display_name") or extension.get("id") or ""),
                        "contribution": contribution,
                    }
                )

        if not entries:
            continue

        active_entries = [
            item
            for item in entries
            if _extension_contribution_active(item["contribution"])
        ]
        ready = 0
        attention = 0
        approval = 0
        packages = sorted(
            {
                str(item["package_label"])
                for item in entries
                if str(item["package_label"]).strip()
            }
        )
        for item in entries:
            contribution = item["contribution"]
            health = contribution.get("health")
            health_state = health.get("state") if isinstance(health, dict) else ""
            status = str(contribution.get("status") or health_state or "").strip().lower()
            permission_profile = contribution.get("permission_profile")
            if _extension_contribution_active(contribution) and (
                (bool(health.get("ready")) if isinstance(health, dict) else False)
                or status in {"ready", "active"}
            ):
                ready += 1
            if status in {
                "degraded",
                "invalid",
                "invalid_config",
                "requires_config",
                "planned",
                "overridden",
            } or (
                isinstance(permission_profile, dict)
                and str(permission_profile.get("status") or "") == "missing_permissions"
            ):
                attention += 1
            if (
                isinstance(permission_profile, dict)
                and bool(permission_profile.get("requires_approval"))
            ) or str(contribution.get("approval_behavior") or "") == "always":
                approval += 1

        families.append(
            {
                "type": family_type,
                "label": label,
                "total": len(active_entries),
                "installed": len(entries),
                "ready": ready,
                "attention": attention,
                "approval": approval,
                "packages": packages,
            }
        )

    return {
        "summary": {
            "family_count": len(families),
            "active_family_count": sum(1 for item in families if int(item.get("total") or 0) > 0),
            "attention_family_count": sum(1 for item in families if int(item.get("attention") or 0) > 0),
            "approval_family_count": sum(1 for item in families if int(item.get("approval") or 0) > 0),
        },
        "families": families,
    }


def _observer_source_adapter_payload() -> dict[str, Any]:
    from src.extensions.source_operations import list_source_adapter_inventory

    inventory = list_source_adapter_inventory()
    adapters = [
        {
            "name": str(item.get("name") or ""),
            "provider": str(item.get("provider") or ""),
            "source_kind": str(item.get("source_kind") or ""),
            "authenticated": bool(item.get("authenticated")),
            "runtime_state": str(item.get("runtime_state") or "unknown"),
            "adapter_state": str(item.get("adapter_state") or "unknown"),
            "contracts": [
                str(contract)
                for contract in item.get("contracts", [])
                if isinstance(contract, str) and contract.strip()
            ],
            "degraded_reason": str(item.get("degraded_reason") or "").strip() or None,
            "next_best_sources": [
                {
                    "name": str(candidate.get("name") or ""),
                    "reason": str(candidate.get("reason") or ""),
                    "description": str(candidate.get("description") or ""),
                }
                for candidate in item.get("next_best_sources", [])
                if isinstance(candidate, dict)
            ],
        }
        for item in inventory.get("adapters", [])
        if isinstance(item, dict)
    ]
    authenticated_adapters = [item for item in adapters if item["authenticated"]]
    return {
        "summary": {
            "adapter_count": len(adapters),
            "ready_adapter_count": sum(1 for item in adapters if item["adapter_state"] == "ready"),
            "degraded_adapter_count": sum(1 for item in adapters if item["adapter_state"] != "ready"),
            "authenticated_adapter_count": len(authenticated_adapters),
            "authenticated_ready_adapter_count": sum(
                1 for item in authenticated_adapters if item["adapter_state"] == "ready"
            ),
            "authenticated_degraded_adapter_count": sum(
                1 for item in authenticated_adapters if item["adapter_state"] != "ready"
            ),
        },
        "adapters": adapters,
    }


def _presence_surface_status(contribution: dict[str, Any]) -> str:
    health = contribution.get("health")
    health_state = health.get("state") if isinstance(health, dict) else ""
    return str(contribution.get("status") or health_state or "unknown").strip().lower() or "unknown"


def _presence_surface_attention(contribution: dict[str, Any]) -> bool:
    permission_profile = contribution.get("permission_profile")
    status = _presence_surface_status(contribution)
    return status in {
        "degraded",
        "disabled",
        "invalid",
        "invalid_config",
        "overridden",
        "planned",
        "requires_config",
    } or (
        isinstance(permission_profile, dict)
        and str(permission_profile.get("status") or "") == "missing_permissions"
    )


def _presence_surface_ready(contribution: dict[str, Any]) -> bool:
    health = contribution.get("health")
    status = _presence_surface_status(contribution)
    return _extension_contribution_active(contribution) and (
        (bool(health.get("ready")) if isinstance(health, dict) else False)
        or status in {"ready", "active", "connected", "loaded", "enabled"}
    )


def _presence_surface_kind(contribution_type: str) -> str:
    return {
        "channel_adapters": "channel_adapter",
        "messaging_connectors": "messaging_connector",
        "node_adapters": "node_adapter",
        "browser_providers": "browser_provider",
        "observer_definitions": "observer_definition",
    }.get(contribution_type, contribution_type)


def _presence_surface_label(contribution: dict[str, Any]) -> str:
    contribution_type = str(contribution.get("type") or "")
    name = str(contribution.get("name") or "").strip()
    if contribution_type == "browser_providers":
        return name or "browser provider"
    if contribution_type == "channel_adapters":
        transport = str(contribution.get("transport") or "channel").replace("_", " ")
        return name or f"{transport} channel"
    if contribution_type == "messaging_connectors":
        platform = str(contribution.get("platform") or "messaging").replace("_", " ")
        return name or f"{platform} messaging"
    if contribution_type == "observer_definitions":
        source_type = str(contribution.get("source_type") or "observer").replace("_", " ")
        return name or f"{source_type} observer"
    if contribution_type == "node_adapters":
        return name or "node adapter"
    return name or contribution_type.replace("_", " ")


def _presence_surface_detail(contribution: dict[str, Any], *, package_label: str) -> str:
    contribution_type = str(contribution.get("type") or "")
    label = _presence_surface_label(contribution)
    status = _presence_surface_status(contribution).replace("_", " ")
    if contribution_type == "channel_adapters":
        transport = str(contribution.get("transport") or "channel").replace("_", " ")
        return f"{package_label} exposes {label} for {transport} delivery ({status})."
    if contribution_type == "messaging_connectors":
        platform = str(contribution.get("platform") or "messaging").replace("_", " ")
        return f"{package_label} exposes {label} on {platform} ({status})."
    if contribution_type == "observer_definitions":
        source_type = str(contribution.get("source_type") or "observer").replace("_", " ")
        return f"{package_label} adds {label} for {source_type} observation ({status})."
    if contribution_type == "browser_providers":
        return f"{package_label} exposes {label} for packaged browser reach ({status})."
    if contribution_type == "node_adapters":
        return f"{package_label} adds {label} for companion execution or device reach ({status})."
    return f"{package_label} exposes {label} ({status})."


def _presence_surface_repair_hint(contribution: dict[str, Any]) -> str | None:
    status = _presence_surface_status(contribution)
    contribution_type = str(contribution.get("type") or "")
    if status in {"ready", "active", "connected", "loaded", "enabled"}:
        return None
    if status == "requires_config":
        return "Finish connector configuration in the operator surface before routing follow-through here."
    if status == "planned":
        return "Enable the packaged contribution and confirm its runtime prerequisites in the operator surface."
    if status == "overridden":
        return "Inspect the competing packaged contribution that currently owns this surface."
    if status == "disabled":
        return "Re-enable this packaged contribution in extension lifecycle state."
    if contribution_type == "channel_adapters":
        return "Inspect channel routing and extension diagnostics in the operator surface."
    if contribution_type == "browser_providers":
        return "Inspect browser provider diagnostics and remote-browser prerequisites in the operator surface."
    if contribution_type == "observer_definitions":
        return "Inspect observer package state and manifest diagnostics in the operator surface."
    if contribution_type == "node_adapters":
        return "Inspect node-adapter diagnostics and daemon prerequisites in the operator surface."
    return "Inspect extension diagnostics and runtime prerequisites in the operator surface."


def _presence_surface_follow_up_prompt(contribution: dict[str, Any]) -> str | None:
    contribution_type = str(contribution.get("type") or "")
    if contribution_type not in {"channel_adapters", "messaging_connectors"}:
        return None
    if not _presence_surface_ready(contribution):
        return None
    if not _presence_surface_allows_follow_up(
        _presence_surface_boundary_pairing_fields(
            contribution, kind=_presence_surface_kind(contribution_type)
        )
    ):
        return None
    label = _presence_surface_label(contribution)
    return (
        f"Plan guarded follow-through for {label}. Confirm the audience, target reference, "
        "channel scope, and approval boundaries before acting."
    )


def _record_mapping(value: Any, *keys: str) -> dict[str, Any]:
    for key in keys:
        candidate = value.get(key) if isinstance(value, dict) else getattr(value, key, None)
        if isinstance(candidate, dict):
            return candidate
    return {}


def _record_string(value: Any, *keys: str) -> str | None:
    for key in keys:
        candidate = value.get(key) if isinstance(value, dict) else getattr(value, key, None)
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
        if isinstance(candidate, list):
            parts = [str(item).strip() for item in candidate if str(item).strip()]
            if parts:
                return ", ".join(parts)
    return None


def _record_bool(value: Any, *keys: str) -> bool | None:
    for key in keys:
        candidate = value.get(key) if isinstance(value, dict) else getattr(value, key, None)
        if isinstance(candidate, bool):
            return candidate
    return None


def _presence_surface_boundary_pairing_fields(source: Any, *, kind: str) -> dict[str, Any]:
    boundary = _record_mapping(source, "boundary", "channel_boundary", "trust_boundary")
    pairing = _record_mapping(source, "pairing", "device_pairing")
    revocation = _record_mapping(source, "revocation", "device_revocation")
    pairing_state = (
        _record_string(source, "pairing_state", "device_pairing_state")
        or _record_string(pairing, "state", "status")
    )
    revocation_state = (
        _record_string(source, "revocation_state", "device_revocation_state")
        or _record_string(revocation, "state", "status")
    )
    trust_state = (
        _record_string(source, "trust_state")
        or _record_string(boundary, "trust_state", "trust", "state")
    )
    revoked_flag = _record_bool(source, "revoked", "device_revoked")
    paired_flag = _record_bool(source, "paired", "device_paired")
    requires_pairing = (
        _record_bool(source, "requires_pairing", "pairing_required")
        or _record_bool(pairing, "required", "requires_pairing")
        or False
    )
    normalized_pairing = str(pairing_state or "").strip().lower()
    normalized_revocation = str(revocation_state or "").strip().lower()
    revoked = bool(revoked_flag) or normalized_revocation in {"revoked", "revocation_active", "blocked_revoked"}
    paired = paired_flag
    if paired is None and normalized_pairing:
        if normalized_pairing in {"paired", "trusted", "linked", "active", "verified"}:
            paired = True
        elif normalized_pairing in {"unpaired", "not_paired", "requires_pairing", "pairing_required", "revoked"}:
            paired = False
    device_reach_allowed = _record_bool(source, "device_reach_allowed", "reach_allowed")
    blocked_reason = _record_string(source, "blocked_reason", "device_blocked_reason")
    if revoked:
        device_reach_allowed = False
        blocked_reason = blocked_reason or "device pairing was revoked"
    elif paired is False or normalized_pairing in {"unpaired", "not_paired", "requires_pairing", "pairing_required"}:
        device_reach_allowed = False
        blocked_reason = blocked_reason or "device is not paired"
    elif str(trust_state or "").strip().lower() in {"untrusted", "not_trusted", "revoked", "staged"}:
        device_reach_allowed = False
        blocked_reason = blocked_reason or "trusted live reach is not confirmed"
    elif kind in {"messaging_connector", "node_adapter"} and paired is not True:
        pairing_state = pairing_state or "unreported"
        requires_pairing = True
        device_reach_allowed = False
        blocked_reason = blocked_reason or "live pairing is not confirmed"

    return {
        "boundary_posture": (
            _record_string(source, "boundary_posture", "channel_boundary_posture", "trust_boundary_posture")
            or _record_string(boundary, "posture", "status", "state")
        ),
        "boundary_scope": (
            _record_string(source, "boundary_scope", "channel_boundary", "trust_boundary_scope")
            or _record_string(boundary, "scope", "name", "boundary")
        ),
        "trust_state": trust_state,
        "pairing_state": pairing_state,
        "revocation_state": revocation_state,
        "paired": paired,
        "revoked": revoked,
        "requires_pairing": bool(requires_pairing),
        "device_reach_allowed": device_reach_allowed,
        "blocked_reason": blocked_reason,
    }


def _presence_surface_allows_follow_up(surface: dict[str, Any]) -> bool:
    if surface.get("device_reach_allowed") is False:
        return False
    if bool(surface.get("revoked")):
        return False
    pairing_state = str(surface.get("pairing_state") or "").strip().lower()
    if pairing_state in {"unpaired", "not_paired", "requires_pairing", "pairing_required", "revoked"}:
        return False
    revocation_state = str(surface.get("revocation_state") or "").strip().lower()
    if revocation_state in {"revoked", "revocation_active", "blocked_revoked"}:
        return False
    return True


def _browser_provider_surface_detail(item: Any, *, package_label: str) -> str:
    provider_kind = str(getattr(item, "provider_kind", "") or "browser").replace("_", " ")
    runtime_state = str(getattr(item, "runtime_state", "") or "unknown").replace("_", " ")
    name = str(getattr(item, "name", "") or "browser provider")
    if str(getattr(item, "runtime_state", "") or "") == "staged_local_fallback":
        return (
            f"{package_label} exposes {name} as a {provider_kind} browser provider, "
            "but remote browser reach still falls back to the local runtime."
        )
    return f"{package_label} exposes {name} as a {provider_kind} browser provider ({runtime_state})."


def _browser_provider_surface_repair_hint(item: Any) -> str | None:
    runtime_state = str(getattr(item, "runtime_state", "") or "")
    if runtime_state == "ready":
        return None
    if runtime_state == "requires_config":
        return "Finish browser provider configuration before routing browser-assisted follow-through here."
    if runtime_state == "disabled":
        return "Re-enable this browser provider in extension lifecycle state."
    if runtime_state == "staged_local_fallback":
        return "Inspect remote browser transport prerequisites before relying on this packaged browser reach."
    return "Inspect browser provider diagnostics and runtime prerequisites in the operator surface."


def _browser_provider_follow_up_prompt(item: Any) -> str | None:
    if not bool(getattr(item, "selected", False)):
        return None
    runtime_state = str(getattr(item, "runtime_state", "") or "")
    if runtime_state not in {"ready", "staged_local_fallback"}:
        return None
    name = str(getattr(item, "name", "") or "browser provider")
    if runtime_state == "staged_local_fallback":
        return (
            f"Plan guarded browser-assisted follow-through via {name}. Remote browser reach still falls back "
            "to the local runtime, so confirm the target page, authentication boundary, and fallback expectations before acting."
        )
    return (
        f"Plan guarded browser-assisted follow-through via {name}. Confirm the target page, "
        "authentication boundary, and fallback expectations before acting."
    )


def _node_adapter_surface_detail(item: Any, *, package_label: str) -> str:
    name = str(getattr(item, "name", "") or "node adapter")
    adapter_kind = str(getattr(item, "adapter_kind", "") or "companion").replace("_", " ")
    runtime_state = str(getattr(item, "runtime_state", "") or "unknown").replace("_", " ")
    pairing = getattr(item, "pairing", {})
    if not isinstance(pairing, dict):
        pairing = {}
    last_seen = pairing.get("last_seen_at") or "never"
    spool_count = pairing.get("spool_count") or 0
    recovery = pairing.get("recovery_state") or "idle"
    degraded = pairing.get("degraded_state")
    detail = (
        f"{package_label} adds {name} for {adapter_kind} device or companion reach "
        f"({runtime_state}; last seen {last_seen}; spool {spool_count}; recovery {recovery})."
    )
    return f"{detail} Degraded: {degraded}." if degraded else detail


def _node_adapter_surface_repair_hint(item: Any) -> str | None:
    runtime_state = str(getattr(item, "runtime_state", "") or "")
    if runtime_state in {"staged_link", "staged_canvas"}:
        return None
    if runtime_state == "requires_config":
        return "Finish node-adapter configuration before routing companion or device follow-through here."
    if runtime_state == "disabled":
        return "Re-enable this node adapter in extension lifecycle state."
    return "Inspect node-adapter diagnostics and daemon prerequisites in the operator surface."


def _node_adapter_follow_up_prompt(item: Any) -> str | None:
    if str(getattr(item, "runtime_state", "") or "") not in {"staged_link", "staged_canvas"}:
        return None
    name = str(getattr(item, "name", "") or "node adapter")
    return (
        f"Plan guarded companion follow-through via {name}. Confirm the target device or canvas scope, "
        "execution boundary, and approval posture before acting."
    )
