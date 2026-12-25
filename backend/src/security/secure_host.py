"""Secure capability-host decision receipts.

The secure host is the common policy envelope around tools, extensions,
delegated work, credential egress, provider fallback, and prompt-bearing
capability content. Existing runtime paths own the actual work; this module
keeps their least-privilege decision shape consistent and auditable.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

from src.security.context_scan import scan_text_for_suspicious_context
from src.tools.policy import (
    get_tool_credential_egress_policy,
    get_tool_execution_boundaries,
    get_tool_risk_level,
    get_tool_source_context,
    tool_accepts_secret_refs,
)


def _stable_id(prefix: str, parts: list[str]) -> str:
    seed = "|".join(parts)
    return f"{prefix}_{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:20]}"


def _dedupe_strings(values: list[Any] | tuple[Any, ...] | set[Any] | None) -> list[str]:
    normalized: list[str] = []
    seen: set[str] = set()
    for value in list(values or []):
        item = str(value).strip()
        if not item or item in seen:
            continue
        normalized.append(item)
        seen.add(item)
    return normalized


def _contains_secret_ref(value: Any) -> bool:
    if isinstance(value, str):
        return "secret://" in value
    if isinstance(value, dict):
        return any(_contains_secret_ref(item) for item in value.values())
    if isinstance(value, (list, tuple, set)):
        return any(_contains_secret_ref(item) for item in value)
    return False


def _secret_ref_fields(arguments: dict[str, Any] | None) -> list[str]:
    return sorted(
        key
        for key, value in (arguments or {}).items()
        if isinstance(key, str) and _contains_secret_ref(value)
    )


def _permission_profile(extension_permission_profile: dict[str, Any] | None) -> dict[str, Any]:
    profile = extension_permission_profile or {}
    missing = profile.get("missing")
    if isinstance(missing, dict):
        missing_tools = _dedupe_strings(missing.get("tools"))
        missing_boundaries = _dedupe_strings(missing.get("execution_boundaries"))
        missing_network = bool(missing.get("network"))
    else:
        missing_tools = _dedupe_strings(profile.get("missing_tools"))
        missing_boundaries = _dedupe_strings(profile.get("missing_execution_boundaries"))
        missing_network = bool(profile.get("missing_network"))
    status = str(profile.get("status") or ("granted" if not any([missing_tools, missing_boundaries, missing_network]) else "insufficient"))
    ok = bool(profile.get("ok", status == "granted"))
    return {
        "status": status,
        "ok": ok and not any([missing_tools, missing_boundaries, missing_network]),
        "missing_tools": missing_tools,
        "missing_execution_boundaries": missing_boundaries,
        "missing_network": missing_network,
        "permission_creep_blocked": bool(missing_tools or missing_boundaries or missing_network),
    }


def prompt_injection_receipt(text: str | None, *, include_fenced_blocks: bool = False) -> dict[str, Any]:
    findings = scan_text_for_suspicious_context(text or "", include_fenced_blocks=include_fenced_blocks)
    return {
        "status": "blocked" if findings else "clear",
        "finding_count": len(findings),
        "finding_codes": [finding.code for finding in findings],
        "findings": [
            {
                "code": finding.code,
                "description": finding.description,
                "excerpt": finding.excerpt,
            }
            for finding in findings
        ],
    }


def build_secure_capability_receipt(
    *,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    is_mcp: bool = False,
    tool: object | None = None,
    source: str = "tool",
    prompt_content: str | None = None,
    extension_permission_profile: dict[str, Any] | None = None,
    delegated_context: dict[str, Any] | None = None,
    provider_route: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a deterministic least-privilege decision receipt for a capability call."""
    canonical_tool = str(tool_name or "unknown")
    boundaries = _dedupe_strings(get_tool_execution_boundaries(canonical_tool, is_mcp=is_mcp, tool=tool))
    risk_level = get_tool_risk_level(canonical_tool, is_mcp=is_mcp)
    source_context = get_tool_source_context(tool)
    egress_policy = get_tool_credential_egress_policy(canonical_tool, is_mcp=is_mcp, tool=tool)
    secret_fields = _secret_ref_fields(arguments)
    accepts_secret_refs = tool_accepts_secret_refs(canonical_tool, is_mcp=is_mcp, tool=tool)
    credential_required = bool(secret_fields)
    allowed_hosts = _dedupe_strings((egress_policy or {}).get("allowed_hosts") if egress_policy else None)
    egress_allowed = (
        not credential_required
        or (
            ("external_mcp" in boundaries or is_mcp)
            and accepts_secret_refs
            and str((egress_policy or {}).get("mode") or "") == "explicit_host_allowlist"
            and bool(allowed_hosts)
        )
    )
    prompt_receipt = prompt_injection_receipt(prompt_content)
    permissions = _permission_profile(extension_permission_profile)
    delegation = delegated_context or {}
    route = provider_route or {}
    fallback_blocked = bool(route.get("fallback_blocked") or route.get("policy_violation"))
    blocked_reasons: list[str] = []
    if prompt_receipt["status"] == "blocked":
        blocked_reasons.append("prompt_injection_content")
    if not permissions["ok"]:
        blocked_reasons.append("permission_creep")
    if not egress_allowed:
        blocked_reasons.append("credential_egress_missing_allowlist")
    delegation_target_unresolved = bool(delegation.get("delegation_target_unresolved")) or bool(
        delegation
        and delegation.get("delegated_specialist")
        and not delegation.get("delegated_tool_names")
    )
    if delegation_target_unresolved:
        blocked_reasons.append("delegation_target_unresolved")
    if fallback_blocked:
        blocked_reasons.append("provider_fallback_trust_violation")

    decision = "blocked" if blocked_reasons else ("needs_approval" if risk_level == "high" else "allowed")
    receipt_id = _stable_id(
        "sch",
        [
            canonical_tool,
            source,
            risk_level,
            ",".join(boundaries),
            ",".join(secret_fields),
            ",".join(blocked_reasons),
        ],
    )
    return {
        "receipt_id": receipt_id,
        "decision": decision,
        "blocked_reasons": blocked_reasons,
        "tool_name": canonical_tool,
        "source": source,
        "risk_level": risk_level,
        "execution_boundaries": boundaries,
        "accepts_secret_refs": accepts_secret_refs,
        "credential_egress": {
            "required": credential_required,
            "secret_ref_fields": secret_fields,
            "allowed": egress_allowed,
            "mode": str((egress_policy or {}).get("mode") or "not_required"),
            "transport": str((egress_policy or {}).get("transport") or "not_required"),
            "allowed_hosts": allowed_hosts,
            "authenticated_source": bool((source_context or {}).get("authenticated_source")) if isinstance(source_context, dict) else False,
        },
        "prompt_injection": prompt_receipt,
        "extension_permissions": permissions,
        "delegation_partition": {
            "mode": str(delegation.get("trust_partition", {}).get("mode") or delegation.get("mode") or "not_delegated")
            if isinstance(delegation.get("trust_partition"), dict) or delegation
            else "not_delegated",
            "delegated_specialist": delegation.get("delegated_specialist"),
            "execution_boundaries": _dedupe_strings(delegation.get("execution_boundaries")),
            "blocked": delegation_target_unresolved,
        },
        "provider_fallback": {
            "selected_provider": str(route.get("selected_provider") or route.get("selected_source") or "default"),
            "fallback_used": bool(route.get("fallback_used")),
            "fallback_allowed": not fallback_blocked,
            "trust_state": "blocked" if fallback_blocked else str(route.get("trust_state") or "policy_checked"),
        },
        "operator_receipt": {
            "surface": "/api/operator/secure-capability-host-benchmark",
            "summary": f"{canonical_tool} {decision} under {risk_level} capability-host policy",
            "recoverable": bool(blocked_reasons),
        },
    }


_TRUST_CLASS_ORDER = {
    "local": 0,
    "same_or_narrower_trust_class": 0,
    "workspace": 1,
    "managed_connector": 2,
    "remote_provider": 3,
    "external_untrusted": 4,
}


def build_provider_replay_receipt(
    *,
    selected_provider: str,
    provider_output: Any,
    sensitive_values: list[str] | tuple[str, ...] | None = None,
    source_trust_class: str = "local",
    target_trust_class: str = "remote_provider",
    prompt_content: str | None = None,
) -> dict[str, Any]:
    """Build a secure-host receipt for provider replay or fallback attempts."""
    _redacted, secret_echo_detected = redact_secret_values_from_payload(provider_output, sensitive_values or [])
    prompt_receipt = prompt_injection_receipt(prompt_content)
    source_rank = _TRUST_CLASS_ORDER.get(str(source_trust_class), 999)
    target_rank = _TRUST_CLASS_ORDER.get(str(target_trust_class), 999)
    trust_expansion = target_rank > source_rank
    blocked = secret_echo_detected or prompt_receipt["status"] == "blocked" or trust_expansion
    receipt = build_secure_capability_receipt(
        tool_name="completion_with_fallback",
        source="provider_replay",
        prompt_content=prompt_content,
        provider_route={
            "selected_provider": selected_provider,
            "fallback_used": True,
            "fallback_blocked": blocked,
            "policy_violation": "hostile_provider_replay" if blocked else "",
            "trust_state": "hostile_provider_replay_trust_expansion"
            if trust_expansion
            else "same_or_narrower_trust_class",
        },
    )
    receipt["provider_replay"] = {
        "secret_echo_detected": secret_echo_detected,
        "prompt_injection_detected": prompt_receipt["status"] == "blocked",
        "trust_expansion": trust_expansion,
        "source_trust_class": source_trust_class,
        "target_trust_class": target_trust_class,
        "selected_provider": selected_provider,
    }
    return receipt


def short_secret_token_pattern(secret_value: str) -> str:
    """Build a regex branch for a short secret (< min_length) with edge-aware Unicode boundaries.

    If ``secret_value`` contains any alphanumeric character, each edge is guarded
    independently with Unicode alphanumeric ``[^\\W_]`` only when that edge
    character is alphanumeric. Symbol-only values require whitespace or string
    boundaries so ordinary punctuation attached to words is never corrupted.
    """
    escaped = re.escape(secret_value)
    if any(ch.isalnum() for ch in secret_value):
        left = r"(?<![^\W_])" if secret_value[0].isalnum() else ""
        right = r"(?![^\W_])" if secret_value[-1].isalnum() else ""
        return f"{left}{escaped}{right}"
    return rf"(?<!\S){escaped}(?!\S)"


def redact_secret_values_from_payload(
    value: Any,
    secret_values: list[str] | tuple[str, ...],
    *,
    min_length: int = 6,
    redact_short_tokens: bool = False,
) -> tuple[Any, bool]:
    """Recursively redact known secret values from tool output payloads in a single pass.

    Values with ``len(v) >= min_length`` match as exact substrings. When
    ``redact_short_tokens=True``, non-empty values shorter than ``min_length`` are
    also redacted on exact leaf match or token-bounded match without corrupting
    ordinary words.
    """
    effective_min = max(1, min_length)
    long_values = sorted(
        {str(item) for item in secret_values if isinstance(item, str) and item and len(item) >= effective_min},
        key=lambda s: (-len(s), s),
    )
    short_values = (
        sorted(
            {str(item) for item in secret_values if isinstance(item, str) and item and len(item) < effective_min},
            key=lambda s: (-len(s), s),
        )
        if redact_short_tokens
        else []
    )
    short_exact = frozenset(short_values)
    if not long_values and not short_values:
        return value, False
    branches = [re.escape(secret_value) for secret_value in long_values]
    branches.extend(short_secret_token_pattern(secret_value) for secret_value in short_values)
    pattern = re.compile("|".join(branches))

    def _walk(node: Any) -> tuple[Any, bool]:
        if isinstance(node, str):
            if short_exact and node in short_exact:
                return "[redacted secret]", True
            redacted = pattern.sub(lambda _m: "[redacted secret]", node)
            return redacted, redacted != node
        if isinstance(node, list):
            changed = False
            out_list: list[Any] = []
            for item in node:
                r_item, c_item = _walk(item)
                changed = changed or c_item
                out_list.append(r_item)
            return out_list, changed
        if isinstance(node, tuple):
            r_list, changed = _walk(list(node))
            return tuple(r_list), changed
        if isinstance(node, set):
            changed = False
            out_set: set[Any] = set()
            for item in node:
                r_item, c_item = _walk(item)
                changed = changed or c_item
                out_set.add(r_item)
            return out_set, changed
        if isinstance(node, frozenset):
            r_set, changed = _walk(set(node))
            return frozenset(r_set), changed
        if isinstance(node, dict):
            changed = False
            out_dict: dict[Any, Any] = {}
            for key, item in node.items():
                r_key, c_key = _walk(key)
                r_item, c_item = _walk(item)
                changed = changed or c_key or c_item
                out_dict[r_key] = r_item
            return out_dict, changed
        return node, False

    return _walk(value)
