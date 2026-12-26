"""Continuity snapshot, thread aggregation, and recovery builders for the Observer API."""

from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any

from src.api.observer_presence import _presence_surface_allows_follow_up


def _timeline_timestamp(value: str | datetime | None) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value or "")


def _continuity_surface(
    *,
    latest_outcome: str | None,
    transport: str | None,
    policy_action: str | None,
) -> str:
    normalized_outcome = latest_outcome or ""
    normalized_action = policy_action or ""
    if transport == "native_notification" or normalized_outcome.startswith("notification_"):
        return "native_notification"
    if normalized_action == "bundle" or normalized_outcome.startswith("bundle") or normalized_outcome == "queued":
        return "bundle_queue"
    if normalized_outcome == "failed":
        return "delivery_failed"
    return "browser"


def _thread_label(thread_id: str | None, session_titles: dict[str, str]) -> str | None:
    if not thread_id:
        return None
    return session_titles.get(thread_id)


def _continuity_timestamp(value: str | None) -> datetime:
    if not value:
        return datetime.min.replace(tzinfo=timezone.utc)
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _continuity_surface_priority(surface: str | None) -> int:
    if surface == "reach":
        return 0
    if surface == "source_adapter":
        return 1
    if surface == "imported_reach":
        return 2
    if surface == "native_notification":
        return 3
    if surface == "bundle_queue":
        return 4
    if surface == "delivery_failed":
        return 5
    return 6


def _summarize_thread_surfaces(surfaces: list[str]) -> str:
    labels = [surface.replace("_", " ") for surface in surfaces]
    if not labels:
        return "ambient follow-up"
    if len(labels) == 1:
        return labels[0]
    return ", ".join(labels[:-1]) + f", and {labels[-1]}"


def _build_continuity_threads(
    *,
    notifications: list[dict[str, Any]],
    queued_insights: list[dict[str, Any]],
    recent_interventions: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    buckets: dict[str, dict[str, Any]] = {}

    def ensure_bucket(
        *,
        thread_id: str | None,
        thread_label: str | None,
        thread_source: str | None,
        continuation_mode: str | None,
        continue_message: str | None,
        created_at: str | None,
        surface: str,
    ) -> dict[str, Any]:
        key = thread_id or "ambient"
        bucket = buckets.get(key)
        if bucket is None:
            bucket = {
                "id": f"thread:{key}",
                "thread_id": thread_id,
                "thread_label": thread_label,
                "thread_source": thread_source or "ambient",
                "continuation_mode": continuation_mode or "open_thread",
                "continue_message": continue_message,
                "item_count": 0,
                "pending_notification_count": 0,
                "queued_insight_count": 0,
                "recent_intervention_count": 0,
                "latest_updated_at": created_at,
                "primary_surface": surface,
                "surfaces": [],
                "open_thread_available": bool(thread_id),
            }
            buckets[key] = bucket
        if thread_label and not bucket.get("thread_label"):
            bucket["thread_label"] = thread_label
        if thread_source and bucket.get("thread_source") == "ambient":
            bucket["thread_source"] = thread_source
        if continuation_mode and bucket.get("continuation_mode") == "open_thread":
            bucket["continuation_mode"] = continuation_mode
        if continue_message and not bucket.get("continue_message"):
            bucket["continue_message"] = continue_message
        if thread_id and not bucket.get("thread_id"):
            bucket["thread_id"] = thread_id
            bucket["open_thread_available"] = True
        if created_at and (
            bucket.get("latest_updated_at") is None
            or _continuity_timestamp(created_at) > _continuity_timestamp(bucket.get("latest_updated_at"))
        ):
            bucket["latest_updated_at"] = created_at
        if surface not in bucket["surfaces"]:
            bucket["surfaces"].append(surface)
        if _continuity_surface_priority(surface) < _continuity_surface_priority(bucket.get("primary_surface")):
            bucket["primary_surface"] = surface
        return bucket

    for item in notifications:
        bucket = ensure_bucket(
            thread_id=item.get("thread_id") or item.get("session_id"),
            thread_label=item.get("thread_label"),
            thread_source=item.get("thread_source"),
            continuation_mode=item.get("continuation_mode"),
            continue_message=item.get("resume_message"),
            created_at=item.get("created_at"),
            surface="native_notification",
        )
        bucket["item_count"] += 1
        bucket["pending_notification_count"] += 1

    for item in queued_insights:
        bucket = ensure_bucket(
            thread_id=item.get("thread_id") or item.get("session_id"),
            thread_label=item.get("thread_label"),
            thread_source=item.get("thread_source"),
            continuation_mode=item.get("continuation_mode"),
            continue_message=item.get("resume_message"),
            created_at=item.get("created_at"),
            surface="bundle_queue",
        )
        bucket["item_count"] += 1
        bucket["queued_insight_count"] += 1

    for item in recent_interventions:
        bucket = ensure_bucket(
            thread_id=item.get("thread_id") or item.get("session_id"),
            thread_label=item.get("thread_label"),
            thread_source=item.get("thread_source"),
            continuation_mode=item.get("continuation_mode"),
            continue_message=item.get("resume_message"),
            created_at=item.get("updated_at"),
            surface=str(item.get("continuity_surface") or "browser"),
        )
        bucket["item_count"] += 1
        bucket["recent_intervention_count"] += 1

    threads = list(buckets.values())
    for bucket in threads:
        bucket["surfaces"] = sorted(
            bucket["surfaces"],
            key=lambda value: (_continuity_surface_priority(value), value),
        )
        thread_name = bucket.get("thread_label") or (
            f"thread {str(bucket['thread_id'])[:6]}" if bucket.get("thread_id") else "ambient follow-up"
        )
        bucket["summary"] = (
            f"{bucket['item_count']} continuity item"
            f"{'' if bucket['item_count'] == 1 else 's'} across {_summarize_thread_surfaces(bucket['surfaces'])} for {thread_name}."
        )

    return sorted(
        threads,
        key=lambda item: (
            -int(item.get("pending_notification_count", 0)),
            -int(item.get("queued_insight_count", 0)),
            -int(item.get("recent_intervention_count", 0)),
            -int(item.get("item_count", 0)),
            -_continuity_timestamp(item.get("latest_updated_at")).timestamp(),
        ),
    )


def _build_continuity_recovery_actions(
    *,
    route_statuses: list[dict[str, Any]],
    imported_reach: dict[str, Any],
    source_adapters: dict[str, Any],
    presence_surfaces: dict[str, Any],
    threads: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    actions: list[dict[str, Any]] = []
    for route in route_statuses:
        status = str(route.get("status") or "")
        if status == "ready":
            continue
        label = f"Repair {route.get('label') or str(route.get('route') or 'reach route').replace('_', ' ')}"
        actions.append({
            "id": f"route:{route.get('route')}",
            "kind": "reach_repair",
            "label": label,
            "detail": str(route.get("summary") or ""),
            "status": status,
            "surface": "reach",
            "route": route.get("route"),
            "repair_hint": route.get("repair_hint"),
            "thread_id": None,
            "continue_message": None,
            "open_thread_available": False,
        })

    for adapter in source_adapters.get("adapters", []):
        if not isinstance(adapter, dict):
            continue
        if str(adapter.get("adapter_state") or "unknown") == "ready":
            continue
        next_best_sources = [
            str(item.get("name") or "")
            for item in adapter.get("next_best_sources", [])
            if isinstance(item, dict) and str(item.get("name") or "").strip()
        ]
        degraded_reason = str(adapter.get("degraded_reason") or "").strip()
        detail = (
            f"{adapter.get('provider') or 'provider'} adapter is "
            f"{str(adapter.get('adapter_state') or 'unknown').replace('_', ' ')}"
        )
        if degraded_reason:
            detail += f" ({degraded_reason})"
        detail += "."
        actions.append({
            "id": f"source:{adapter.get('name')}",
            "kind": "source_adapter_repair",
            "label": f"Restore source adapter {adapter.get('name')}",
            "detail": detail,
            "status": str(adapter.get("adapter_state") or "unknown"),
            "surface": "source_adapter",
            "route": None,
            "repair_hint": (
                f"Next best: {', '.join(next_best_sources[:2])}."
                if next_best_sources
                else "Inspect the typed source adapter inventory and runtime bridge."
            ),
            "thread_id": None,
            "continue_message": None,
            "open_thread_available": False,
        })

    for family in imported_reach.get("families", []):
        if not isinstance(family, dict):
            continue
        attention = int(family.get("attention") or 0)
        if attention <= 0:
            continue
        packages = [
            str(item)
            for item in family.get("packages", [])
            if isinstance(item, str) and item.strip()
        ]
        package_count = len(packages)
        actions.append({
            "id": f"imported:{family.get('type')}",
            "kind": "imported_reach_attention",
            "label": f"Review imported {family.get('label')}",
            "detail": (
                f"{attention} imported contribution"
                f"{'' if attention == 1 else 's'} need attention"
                f"{f' across {package_count} package' if package_count else ''}"
                f"{'' if package_count == 1 else 's' if package_count else ''}."
            ),
            "status": "attention",
            "surface": "imported_reach",
            "route": None,
            "repair_hint": (
                f"Inspect {', '.join(packages[:2])} in the operator surface."
                if packages
                else "Inspect imported capability reach in the operator surface."
            ),
            "thread_id": None,
            "continue_message": None,
            "open_thread_available": False,
        })

    for presence_surface in presence_surfaces.get("surfaces", []):
        if not isinstance(presence_surface, dict):
            continue
        if bool(presence_surface.get("attention")):
            boundary_pairing = {
                "boundary_posture": presence_surface.get("boundary_posture"),
                "boundary_scope": presence_surface.get("boundary_scope"),
                "trust_state": presence_surface.get("trust_state"),
                "pairing_state": presence_surface.get("pairing_state"),
                "revocation_state": presence_surface.get("revocation_state"),
                "device_reach_allowed": presence_surface.get("device_reach_allowed"),
                "blocked_reason": presence_surface.get("blocked_reason"),
            }
            actions.append({
                "id": f"presence:{presence_surface.get('id')}",
                "kind": "presence_repair",
                "label": f"Review presence surface {presence_surface.get('label')}",
                "detail": str(presence_surface.get("detail") or ""),
                "status": str(presence_surface.get("status") or "attention"),
                "surface": "presence",
                "route": str(presence_surface.get("kind") or "") or None,
                "repair_hint": presence_surface.get("repair_hint"),
                "thread_id": None,
                "continue_message": None,
                "open_thread_available": False,
                **boundary_pairing,
            })
            continue
        if (
            str(presence_surface.get("kind") or "")
            in {"channel_adapter", "messaging_connector", "browser_provider", "node_adapter"}
            and bool(presence_surface.get("follow_up_prompt"))
            and _presence_surface_allows_follow_up(presence_surface)
        ):
            boundary_pairing = {
                "boundary_posture": presence_surface.get("boundary_posture"),
                "boundary_scope": presence_surface.get("boundary_scope"),
                "trust_state": presence_surface.get("trust_state"),
                "pairing_state": presence_surface.get("pairing_state"),
                "revocation_state": presence_surface.get("revocation_state"),
                "device_reach_allowed": presence_surface.get("device_reach_allowed"),
                "blocked_reason": presence_surface.get("blocked_reason"),
            }
            actions.append({
                "id": f"presence-follow:{presence_surface.get('id')}",
                "kind": "presence_follow_up",
                "label": f"Plan follow-up via {presence_surface.get('label')}",
                "detail": str(presence_surface.get("detail") or ""),
                "status": "ready",
                "surface": "presence",
                "route": str(presence_surface.get("kind") or "") or None,
                "repair_hint": presence_surface.get("follow_up_hint"),
                "thread_id": None,
                "continue_message": presence_surface.get("follow_up_prompt"),
                "open_thread_available": False,
                **boundary_pairing,
            })

    for thread in threads:
        thread_name = thread.get("thread_label") or (
            f"thread {str(thread['thread_id'])[:6]}" if thread.get("thread_id") else "ambient follow-up"
        )
        actions.append({
            "id": f"followup:{thread['id']}",
            "kind": "thread_follow_up",
            "label": f"Continue {thread_name}",
            "detail": thread["summary"],
            "status": "actionable",
            "surface": thread.get("primary_surface") or "browser",
            "route": None,
            "repair_hint": None,
            "thread_id": thread.get("thread_id"),
            "continue_message": thread.get("continue_message"),
            "open_thread_available": bool(thread.get("thread_id")),
        })

    return sorted(
        actions,
        key=lambda item: (
            0 if item["kind"] == "reach_repair" else
            1 if item["kind"] == "source_adapter_repair" else
            2 if item["kind"] == "presence_repair" else
            3 if item["kind"] == "imported_reach_attention" else
            4 if item["kind"] == "thread_follow_up" else
            5,
            _continuity_surface_priority(item.get("surface")),
            item["label"],
        ),
    )[:8]


def _build_continuity_summary(
    *,
    notifications: list[dict[str, Any]],
    queued_insights: list[dict[str, Any]],
    recent_interventions: list[dict[str, Any]],
    route_statuses: list[dict[str, Any]],
    imported_reach: dict[str, Any],
    source_adapters: dict[str, Any],
    presence_surfaces: dict[str, Any],
    threads: list[dict[str, Any]],
) -> dict[str, Any]:
    degraded_routes = [item for item in route_statuses if str(item.get("status") or "") != "ready"]
    degraded_source_adapters = [
        item
        for item in source_adapters.get("adapters", [])
        if isinstance(item, dict) and str(item.get("adapter_state") or "unknown") != "ready"
    ]
    attention_families = [
        item
        for item in imported_reach.get("families", [])
        if isinstance(item, dict) and int(item.get("attention") or 0) > 0
    ]
    attention_presence_surfaces = [
        item
        for item in presence_surfaces.get("surfaces", [])
        if isinstance(item, dict) and bool(item.get("attention"))
    ]
    paired_presence_surfaces = [
        item
        for item in presence_surfaces.get("surfaces", [])
        if isinstance(item, dict)
        and (
            item.get("paired") is True
            or str(item.get("pairing_state") or "").strip().lower()
            in {"paired", "trusted", "linked", "active", "verified"}
        )
    ]
    unpaired_presence_surfaces = [
        item
        for item in presence_surfaces.get("surfaces", [])
        if isinstance(item, dict)
        and (
            item.get("paired") is False
            or str(item.get("pairing_state") or "").strip().lower()
            in {
                "unpaired",
                "not_paired",
                "requires_pairing",
                "pairing_required",
                "revoked",
            }
        )
    ]
    revoked_presence_surfaces = [
        item
        for item in presence_surfaces.get("surfaces", [])
        if isinstance(item, dict)
        and (
            bool(item.get("revoked"))
            or str(item.get("revocation_state") or "").strip().lower()
            in {
                "revoked",
                "revocation_active",
                "blocked_revoked",
            }
        )
    ]
    blocked_device_surfaces = [
        item
        for item in presence_surfaces.get("surfaces", [])
        if isinstance(item, dict) and item.get("device_reach_allowed") is False
    ]
    ambient_item_count = sum(
        int(item.get("item_count", 0))
        for item in threads
        if not item.get("thread_id")
    )
    continuity_health = "ready"
    primary_surface = "browser"
    recommended_focus: str | None = None

    if degraded_routes:
        top_route = sorted(
            degraded_routes,
            key=lambda item: (
                0 if item.get("status") == "unavailable" else 1,
                str(item.get("label") or ""),
            ),
        )[0]
        continuity_health = "degraded" if top_route.get("status") == "unavailable" else "attention"
        primary_surface = "reach"
        recommended_focus = str(top_route.get("label") or "reach recovery")
    elif degraded_source_adapters:
        lead_adapter = degraded_source_adapters[0]
        continuity_health = "attention"
        primary_surface = "source_adapter"
        recommended_focus = str(lead_adapter.get("name") or "source adapter recovery")
    elif attention_presence_surfaces:
        lead_surface = attention_presence_surfaces[0]
        continuity_health = "attention"
        primary_surface = "presence"
        recommended_focus = str(lead_surface.get("label") or "presence surface review")
    elif attention_families:
        lead_family = attention_families[0]
        continuity_health = "attention"
        primary_surface = "imported_reach"
        recommended_focus = str(lead_family.get("label") or "imported reach review")
    elif threads:
        lead_thread = threads[0]
        continuity_health = "attention"
        primary_surface = str(lead_thread.get("primary_surface") or "browser")
        recommended_focus = str(
            lead_thread.get("thread_label")
            or (f"thread {str(lead_thread['thread_id'])[:6]}" if lead_thread.get("thread_id") else "ambient follow-up")
        )

    return {
        "continuity_health": continuity_health,
        "primary_surface": primary_surface,
        "recommended_focus": recommended_focus,
        "actionable_thread_count": len(threads),
        "ambient_item_count": ambient_item_count,
        "pending_notification_count": len(notifications),
        "queued_insight_count": len(queued_insights),
        "recent_intervention_count": len(recent_interventions),
        "degraded_route_count": len(degraded_routes),
        "degraded_source_adapter_count": len(degraded_source_adapters),
        "attention_family_count": len(attention_families),
        "presence_surface_count": int(presence_surfaces.get("summary", {}).get("surface_count") or 0),
        "attention_presence_surface_count": len(attention_presence_surfaces),
        "paired_presence_surface_count": len(paired_presence_surfaces),
        "unpaired_presence_surface_count": len(unpaired_presence_surfaces),
        "revoked_presence_surface_count": len(revoked_presence_surfaces),
        "blocked_device_surface_count": len(blocked_device_surfaces),
    }


def _continuation_mode(thread_id: str | None) -> str:
    return "resume_thread" if thread_id else "open_thread"


def _notification_payload(item: Any) -> dict[str, Any]:
    if isinstance(item, dict):
        return dict(item)
    to_dict = getattr(item, "to_dict", None)
    if callable(to_dict):
        return dict(to_dict())
    payload = getattr(item, "__dict__", None)
    if isinstance(payload, dict):
        return dict(payload)
    raise TypeError("notification payload is not serializable")


async def build_observer_continuity_snapshot(
    *,
    owner_principal_id: str | None = None,
    operator_session_id: str | None = None,
    list_notifications: Callable[..., Awaitable[list[Any]]],
    list_sessions: Callable[..., Awaitable[list[dict[str, Any]]]],
    reach_payload_fn: Callable[[], dict[str, list[dict[str, Any]]]],
    imported_reach_payload_fn: Callable[[], dict[str, Any]],
    source_adapter_payload_fn: Callable[[], dict[str, Any]],
    presence_surface_payload_fn: Callable[[], dict[str, Any]],
    daemon_status_payload_fn: Callable[..., Awaitable[dict[str, Any]]],
) -> dict[str, Any]:
    """Build a single live continuity snapshot for browser and daemon surfaces."""
    from src.guardian.feedback import guardian_feedback_repository
    from src.observer.insight_queue import insight_queue

    notifications = [
        _notification_payload(item)
        for item in await list_notifications(
            owner_principal_id=owner_principal_id,
            operator_session_id=operator_session_id,
        )
    ]
    queued_insights = await insight_queue.peek_all()
    recent_interventions = await guardian_feedback_repository.list_recent(
        limit=8,
        owner_principal_id=owner_principal_id,
        original_root_id=operator_session_id,
    )
    recent_interventions = [
        item
        for item in recent_interventions
        if getattr(item, "intervention_type", None) != "opportunity"
        or (
            bool(owner_principal_id and operator_session_id)
            and getattr(item, "owner_principal_id", None) == owner_principal_id
            and getattr(item, "original_root_id", None) == operator_session_id
        )
    ]
    session_titles = {
        str(session["id"]): str(session.get("title") or "Untitled session")
        for session in await list_sessions(
            owner_principal_id=owner_principal_id,
        )
        if isinstance(session, dict) and session.get("id")
    }
    if owner_principal_id is not None:
        owned_session_ids = set(session_titles)
        queued_insights = [
            item
            for item in queued_insights
            if (
                not getattr(item, "session_id", None)
                and not getattr(item, "owner_principal_id", None)
                and not getattr(item, "operator_session_id", None)
            )
            or (
                getattr(item, "owner_principal_id", None) == owner_principal_id
                and (
                    not getattr(item, "operator_session_id", None)
                    or getattr(item, "operator_session_id", None) == operator_session_id
                )
            )
            or (
                getattr(item, "session_id", None) in owned_session_ids
                and not getattr(item, "owner_principal_id", None)
            )
        ]
        recent_interventions = [
            item
            for item in recent_interventions
            if not getattr(item, "session_id", None)
            or getattr(item, "session_id", None) in owned_session_ids
        ]
    intervention_thread_map: dict[str, tuple[str | None, str | None]] = {}
    for item in recent_interventions:
        thread_id = getattr(item, "session_id", None)
        intervention_thread_map[item.id] = (
            thread_id,
            session_titles.get(thread_id) if thread_id else None,
        )
    missing_intervention_ids = {
        str(item.intervention_id)
        for item in queued_insights
        if item.intervention_id
        and not getattr(item, "session_id", None)
        and str(item.intervention_id) not in intervention_thread_map
    }
    for intervention_id in missing_intervention_ids:
        fallback_intervention = await guardian_feedback_repository.get(intervention_id)
        fallback_session_id = getattr(fallback_intervention, "session_id", None) if fallback_intervention else None
        if fallback_intervention is None or not fallback_session_id:
            continue
        intervention_thread_map[intervention_id] = (
            fallback_session_id,
            session_titles.get(fallback_session_id),
        )

    reach_payload = reach_payload_fn()
    imported_reach_payload = imported_reach_payload_fn()
    source_adapter_payload = source_adapter_payload_fn()
    presence_surface_payload = presence_surface_payload_fn()

    notifications_payload = [
        {
            **item,
            "created_at": _timeline_timestamp(item.get("created_at")),
            "updated_at": _timeline_timestamp(item.get("updated_at") or item.get("created_at")),
            "thread_id": item.get("thread_id") or item.get("session_id"),
            "thread_label": _thread_label(
                str(item.get("thread_id") or item.get("session_id"))
                if item.get("thread_id") or item.get("session_id")
                else None,
                session_titles,
            ),
        }
        for item in notifications
    ]
    queued_insights_payload = [
        {
            "id": item.id,
            "intervention_id": item.intervention_id,
            "content_excerpt": item.content[:157] + "..." if len(item.content) > 160 else item.content,
            "intervention_type": item.intervention_type,
            "urgency": item.urgency,
            "reasoning": item.reasoning,
            "session_id": getattr(item, "session_id", None),
            "thread_id": getattr(item, "session_id", None) or (
                intervention_thread_map.get(item.intervention_id or "", (None, None))[0]
                if item.intervention_id
                else None
            ),
            "thread_label": _thread_label(
                getattr(item, "session_id", None) or (
                    intervention_thread_map.get(item.intervention_id or "", (None, None))[0]
                    if item.intervention_id
                    else None
                ),
                session_titles,
            ) or (
                intervention_thread_map.get(item.intervention_id or "", (None, None))[1]
                if item.intervention_id
                else None
            ),
            "thread_source": (
                "session"
                if getattr(item, "session_id", None)
                else "intervention_session"
                if item.intervention_id and intervention_thread_map.get(item.intervention_id or "", (None, None))[0]
                else "ambient"
            ),
            "continuation_mode": _continuation_mode(
                getattr(item, "session_id", None) or (
                    intervention_thread_map.get(item.intervention_id or "", (None, None))[0]
                    if item.intervention_id
                    else None
                )
            ),
            "resume_message": (
                f"Follow up on this deferred guardian item: "
                f"{item.content[:157] + '...' if len(item.content) > 160 else item.content}"
            ),
            "created_at": _timeline_timestamp(getattr(item, "created_at", None)),
        }
        for item in queued_insights
    ]
    recent_interventions_payload = [
        {
            "id": getattr(item, "id", None),
            "session_id": getattr(item, "session_id", None),
            "intervention_type": getattr(item, "intervention_type", None),
            "content_excerpt": getattr(item, "content_excerpt", "") or "",
            "policy_action": getattr(item, "policy_action", "") or "",
            "policy_reason": getattr(item, "policy_reason", "") or "",
            "delivery_decision": getattr(item, "delivery_decision", None),
            "latest_outcome": getattr(item, "latest_outcome", "") or "",
            "transport": getattr(item, "transport", None),
            "notification_id": getattr(item, "notification_id", None),
            "feedback_type": getattr(item, "feedback_type", None),
            "thread_id": getattr(item, "session_id", None),
            "thread_label": _thread_label(getattr(item, "session_id", None), session_titles),
            "thread_source": "session" if getattr(item, "session_id", None) else "ambient",
            "continuation_mode": _continuation_mode(getattr(item, "session_id", None)),
            "resume_message": (
                f"Continue from this guardian intervention: {getattr(item, 'content_excerpt', None)}"
                if getattr(item, "content_excerpt", None)
                else "Continue from this guardian intervention."
            ),
            "updated_at": _timeline_timestamp(getattr(item, "updated_at", None)),
            "continuity_surface": _continuity_surface(
                latest_outcome=getattr(item, "latest_outcome", None),
                transport=getattr(item, "transport", None),
                policy_action=getattr(item, "policy_action", None),
            ),
        }
        for item in recent_interventions
    ]
    thread_payload = _build_continuity_threads(
        notifications=notifications_payload,
        queued_insights=queued_insights_payload,
        recent_interventions=recent_interventions_payload,
    )
    recovery_actions_payload = _build_continuity_recovery_actions(
        route_statuses=reach_payload["route_statuses"],
        imported_reach=imported_reach_payload,
        source_adapters=source_adapter_payload,
        presence_surfaces=presence_surface_payload,
        threads=thread_payload,
    )
    summary_payload = _build_continuity_summary(
        notifications=notifications_payload,
        queued_insights=queued_insights_payload,
        recent_interventions=recent_interventions_payload,
        route_statuses=reach_payload["route_statuses"],
        imported_reach=imported_reach_payload,
        source_adapters=source_adapter_payload,
        presence_surfaces=presence_surface_payload,
        threads=thread_payload,
    )

    return {
        "daemon": await daemon_status_payload_fn(
            owner_principal_id=owner_principal_id,
            operator_session_id=operator_session_id,
        ),
        "notifications": notifications_payload,
        "queued_insights": queued_insights_payload,
        "queued_insight_count": len(queued_insights),
        "recent_interventions": recent_interventions_payload,
        "reach": reach_payload,
        "imported_reach": imported_reach_payload,
        "source_adapters": source_adapter_payload,
        "presence_surfaces": presence_surface_payload,
        "summary": summary_payload,
        "threads": thread_payload,
        "recovery_actions": recovery_actions_payload,
    }
