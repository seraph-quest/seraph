"""Retired VLM wrapper runtime: identifiers and a fixed status only (ADR-040).

The env-driven local VLM wrapper (``SERAPH_VLM_*``, ``LOCAL_VLM_*``) is gone.
The operator's own server, chosen per slot in Settings → Model, is the only
path to an operator-run model. This module keeps the screenshot profile
identity, the direct-chat route check and a fixed, unconfigured status for
callers that still report it. It reads no settings and contacts nothing.
"""

from __future__ import annotations

# Canonical active profile identity. The old local-vlm name is intentionally
# not reused, so persisted local proofs/configuration cannot look current.
SCREENSHOT_VLM_PROFILE_ID = "openrouter-screenshot-vision"

LOCAL_VLM_RETIRED_REASON = "local_vlm_retired"


def effective_vlm_status(*, live_probe: dict[str, object] | None = None) -> dict[str, object]:
    """Return the fixed status of the retired local VLM wrapper.

    Nothing is configured and nothing is active, whatever the environment
    says: leftover ``SERAPH_VLM_*`` values are ignored (ADR-040).
    """
    status: dict[str, object] = {
        "mode": "retired",
        "active": False,
        "disabled_reason": LOCAL_VLM_RETIRED_REASON,
        "configured": False,
        "base_url": "",
        "backend_url": "",
        "chat_api_base": "",
        "chat_completion_endpoint": "",
        "chat_health_endpoint": "",
        "queue_status_endpoint": "",
        "health_endpoint": "",
        "backend_health_endpoint": "",
        "api_key_configured": False,
    }
    if live_probe is not None:
        status["live_probe"] = live_probe
    return status


def deferred_vlm_live_probe(reason: str = LOCAL_VLM_RETIRED_REASON) -> dict[str, object]:
    """Return the never-probed placeholder; the retired wrapper is never contacted."""
    return {
        "checked": False,
        "reachable": False,
        "reason": reason,
        "health": _unprobed_endpoint(),
        "backend_health": _unprobed_endpoint(),
        "queue_status": _unprobed_endpoint(),
        "chat_proxy": _unprobed_endpoint(),
    }


async def direct_local_chat_route_error(
    *,
    timeout_seconds: float = 0.75,
    runtime_path: str | None = None,
) -> str | None:
    """Return a route error for direct chat callers.

    Canonical chat and onboarding paths dispatch through the governed model
    fabric (the NEAR TEE or own-server text slot), so they get no error. Any
    other caller has no route: the local chat path is retired.
    """
    if runtime_path:
        try:
            from src.model_fabric.caller_context import is_canonical_inference_route

            if is_canonical_inference_route(runtime_path):
                return None
        except (ImportError, ValueError):
            pass
    return LOCAL_VLM_RETIRED_REASON


def _unprobed_endpoint() -> dict[str, object]:
    return {"checked": False, "ok": False, "status_code": None, "error": ""}
