"""ADR-035 provider retirement policy.

OpenRouter is retired by policy: no route may make new OpenRouter contact.
Retained configuration, credentials, receipts, ledger rows and settlement
stay readable so contacted liabilities can still be reconciled.

Retirement is a code-level policy, not a setting. No environment variable,
settings file or API request can re-enable OpenRouter; reactivating any
provider requires a superseding ADR. The module flag exists only so isolated
regression tests that pin historical OpenRouter mechanics can opt back in
through an explicit fixture (``tests/conftest.py::openrouter_legacy_reenabled``).
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
import logging
import os
from pathlib import Path
from urllib.parse import urlsplit

from .contracts import NoCompliantModelRouteError

OPENROUTER_RETIRED_REASON = "openrouter_retired"
NO_ACTIVE_PROVIDER_REASON = "no_active_provider"
# ADR-040: a request with no governed context has no route. Only the NEAR TEE
# and own-server adapters (and the selector-gated governed transport) carry
# inference; there is no ungoverned LiteLLM transport.
NO_GOVERNED_ROUTE_REASON = "no_governed_route"
NO_GOVERNED_ROUTE_LABEL = ("This request has no model route: only NEAR AI or your own server, "
    "chosen in Settings → Model, can answer it")
OPENROUTER_RETIRED_LABEL = "Retired (ADR-035) — no new requests; existing costs can still be settled"

# Test-only override seam; production code never assigns this.
_OPENROUTER_RETIRED = True


class ProviderRetiredError(PermissionError):
    """A precontact denial: the selected provider is retired by policy.

    It stays a ``PermissionError`` so existing fail-closed callers keep
    treating it as unavailable authority. Chat and agent boundaries convert it
    to ``NoCompliantModelRouteError`` with the same stable reason through
    ``retired_as_route_error`` so operators see ``openrouter_retired``.
    """

    def __init__(self, code: str = OPENROUTER_RETIRED_REASON) -> None:
        super().__init__(code)
        self.code = code
        self.reason_codes = (code,)


class OpenRouterRetiredRouteError(NoCompliantModelRouteError):
    """The canonical no-contact route denial for retired OpenRouter.

    A ``NoCompliantModelRouteError`` so every existing route-denial handler
    applies; its ``str`` and ``reason_codes`` carry ``openrouter_retired`` so
    callers that only log ``str(exc)`` still record the stable reason.
    """

    code = OPENROUTER_RETIRED_REASON

    def __init__(self, reason_codes: tuple[str, ...] = (OPENROUTER_RETIRED_REASON,)) -> None:
        super().__init__(reason_codes)


@contextmanager
def retired_as_route_error():
    """Re-raise a retirement denial as the canonical no-contact route error."""
    try:
        yield
    except ProviderRetiredError as exc:
        raise OpenRouterRetiredRouteError((exc.code,)) from exc


def openrouter_retired() -> bool:
    return _OPENROUTER_RETIRED is not False


def provider_retirement_reason(provider_kind: object) -> str | None:
    """Return the stable retirement reason for a provider kind, if any."""
    if provider_kind == "openrouter" and openrouter_retired():
        return OPENROUTER_RETIRED_REASON
    return None


def is_openrouter_destination(*, api_base: object = None, model_id: object = None) -> bool:
    host = (urlsplit(str(api_base or "")).hostname or "").lower()
    if host == "openrouter.ai" or host.endswith(".openrouter.ai"):
        return True
    return str(model_id or "").strip().lower().startswith("openrouter/")


def assert_openrouter_contact_allowed(*, provider_kind: object = None, api_base: object = None,
        model_id: object = None) -> None:
    """Fail closed before any OpenRouter transport is built."""
    if not openrouter_retired():
        return
    if provider_kind == "openrouter" or is_openrouter_destination(api_base=api_base, model_id=model_id):
        raise ProviderRetiredError()


NO_ACTIVE_PROVIDER_LABEL = "No active inference provider — configure the NEAR TEE slot for this route in Settings"
PROVIDER_POLICY_REVOKED_REASON = "provider_policy_revoked"
# #1159 refusal of a vertical with no NEAR TEE adapter. Since #1184 every
# vertical has one and nothing new is refused with it; the code stays so
# Tasks already blocked with it keep their stable label.
NEAR_TEE_ROUTE_UNSUPPORTED_REASON = "near_tee_route_unsupported"
NEAR_TEE_ROUTE_UNSUPPORTED_LABEL = ("This capability is not yet available on NEAR TEE; tracked in #1159. "
    "Its model step still uses the retired OpenRouter adapter, so nothing was contacted")

# Local NEAR TEE slot reasons ``near_tee_slot_block_reason`` can return for a
# configured slot (status ready). With the fixed codes above they are the whole
# closed set a vertical route block can carry.
NEAR_TEE_SLOT_BLOCK_REASONS = frozenset({
    "near_tee_slot_unconfigured", "near_tee_slot_disabled", "near_tee_embedding_evidence_required",
    "near_tee_purpose_consent_required", "near_tee_credential_required",
})
# ADR-040: local reasons ``own_server_slot_block_reason`` returns for a slot
# the operator moved to their own server, and the request failures a ready
# slot can report. Each has a plain label that names the server's host and
# points to Settings → Model; ``{server}`` / ``{Server}`` become "your own
# server at <host>" (``own_server_reason_label``).
OWN_SERVER_SLOT_LABELS = {
    "own_server_slot_unconfigured": "This slot is set to {server} but has no model yet. Pick one in Settings → Model.",
    "own_server_slot_disabled": "This slot is set to {server} but is turned off in Settings → Model.",
    "own_server_slot_not_implemented": "{Server} cannot serve this slot yet. Choose NEAR AI for it in Settings → Model.",
    "own_server_base_url_required": "Enter your server's address in Settings → Model.",
    "own_server_not_checked": "Check {server} in Settings → Model before using it.",
    "own_server_address_changed": ("The address of {server} changed since you checked it. "
        "Check the server again in Settings → Model."),
    "own_server_model_not_listed": ("{Server} no longer lists the model chosen for this slot. "
        "Pick another model or check the server again in Settings → Model."),
    "own_server_purpose_consent_required": "Confirm in Settings → Model that this slot may send data to {server}.",
    "own_server_unreachable": ("{Server} did not answer. Check that it is running, "
        "or choose NEAR AI for this slot in Settings → Model."),
    "own_server_timeout": ("{Server} did not answer in time. A model that is still loading can be slow; "
        "try again, or raise the timeout in Settings → Model."),
    "own_server_deadline_insufficient": ("There was not enough time left to ask {server}. "
        "Try again, or raise the timeout in Settings → Model."),
    "own_server_http_error": "{Server} refused the request. Check the server and its model in Settings → Model.",
    "own_server_redirect_refused": ("{Server} answered with a redirect, which Seraph never follows. "
        "Check the address in Settings → Model."),
    "own_server_input_too_large": "The request is larger than this slot's input limit in Settings → Model.",
    "own_server_credential_unavailable": ("The API key for {server} could not be read. "
        "Enter it again in Settings → Model."),
    # ADR-040 PR 4: vision and embedding.
    "own_server_embedding_test_required": ("Run Test for memory search on {server} in Settings → Model, "
        "so Seraph knows the size of its vectors."),
    "own_server_embedding_dimension_mismatch": ("{Server} returned vectors of another size than the last Test. "
        "Run Test again in Settings → Model, then re-index memory."),
    "own_server_vision_output_invalid": ("{Server} did not return a usable screenshot analysis. "
        "Check the screenshots model in Settings → Model."),
    "own_server_memory_egress_destination_required": ("Confirm in Settings → Model that memory text may be "
        "sent to {server} for the re-index."),
    "own_server_memory_egress_destination_changed": ("The memory search server changed since you confirmed "
        "the re-index. Confirm it again in Settings → Model."),
    # The re-index on the own server (never NEAR wording; ADR-040).
    "own_server_memory_egress_acknowledgement_required": ("Tick the box naming {server} before re-indexing "
        "memory in Settings → Model."),
    "own_server_reindex_already_running": "A re-index into {server} is already running.",
    "own_server_reindex_interrupted": ("The last re-index into {server} was interrupted. "
        "Start it again to resume."),
    "own_server_reindex_interrupted_job_unclosed": ("Seraph could not close the interrupted re-index into "
        "{server}. Try again."),
    "own_server_reindex_job_not_found": "Seraph has no such re-index into {server}.",
    "own_server_reindex_over_cap": ("There are more memories than one re-index into {server} covers; "
        "recall matches words until all are indexed."),
    "own_server_reindex_items_remaining": "Some memories are not indexed on {server} yet. Start the re-index again.",
    "own_server_reindex_failed": "The re-index into {server} failed. Start it again to resume.",
    "own_server_index_stale": "Memories changed since the re-index into {server}. Start it again.",
    "own_server_index_changed_during_run": ("Memories changed during the re-index into {server}. "
        "Start it again."),
    "own_server_embedding_metadata_unavailable": ("Seraph can't read the memory search setup for {server}. "
        "Reload Settings → Model."),
}
OWN_SERVER_FALLBACK_LABEL = "{Server} could not answer this request. Check the server in Settings → Model."
OWN_SERVER_SLOT_BLOCK_REASONS = frozenset({"own_server_slot_unconfigured", "own_server_slot_disabled",
    "own_server_slot_not_implemented", "own_server_base_url_required", "own_server_not_checked",
    "own_server_address_changed", "own_server_model_not_listed", "own_server_purpose_consent_required",
    "own_server_embedding_test_required"})
ROUTE_BLOCK_REASONS = frozenset({OPENROUTER_RETIRED_REASON, NO_ACTIVE_PROVIDER_REASON,
    NO_GOVERNED_ROUTE_REASON, PROVIDER_POLICY_REVOKED_REASON, NEAR_TEE_ROUTE_UNSUPPORTED_REASON}) | NEAR_TEE_SLOT_BLOCK_REASONS \
    | OWN_SERVER_SLOT_BLOCK_REASONS


def _own_server_host(base_url: str | None = None) -> str | None:
    """The configured own server's host (local, no contact), or None."""
    try:
        if base_url is None:
            from .configuration import read_model_fabric_configuration
            base_url = getattr(read_model_fabric_configuration().own_server, "base_url", None)
        if not base_url:
            return None
        from .own_server_endpoint import parse_base_url
        return parse_base_url(base_url).host
    except Exception:
        return None


def own_server_reason_label(reason: str | None, *, base_url: str | None = None, host: str | None = None,
                            default: str | None = None) -> str | None:
    """The plain own-server label for ``reason`` naming the server's host.

    ``host`` (or the host of ``base_url``, else of the configured base URL)
    fills the label. None for a code that is not an own-server code unless
    ``default`` is given.
    """
    template = OWN_SERVER_SLOT_LABELS.get(reason or "")
    if template is None:
        if default is None and not str(reason or "").startswith("own_server_"):
            return None
        template = default if default is not None else OWN_SERVER_FALLBACK_LABEL
    host = host or _own_server_host(base_url)
    server = f"your own server at {host}" if host else "your own server"
    return template.format(server=server, Server=server[0].upper() + server[1:])


def inference_block_reason(configured, *, near_tee_ready: bool, near_tee_reason: str | None) -> str | None:
    """The one precedence for "why inference is blocked" (Settings and verticals).

    ADR-035, with OpenRouter retired: none when a slot is ready (NEAR TEE or,
    ADR-040, the operator's own server; callers pass either as
    ``near_tee_ready`` / ``near_tee_reason``); else a global egress revocation
    first, then the slot's own reason (credential missing, receipt stale,
    address changed, ...), then ``openrouter_retired`` when retained
    OpenRouter configuration exists, else ``no_active_provider``.
    """
    if near_tee_ready or not openrouter_retired():
        return None
    if getattr(configured, "egress_revoked", False):
        return PROVIDER_POLICY_REVOKED_REASON
    if near_tee_reason:
        return near_tee_reason
    return OPENROUTER_RETIRED_REASON if getattr(configured, "openrouter_setup", None) is not None \
        else NO_ACTIVE_PROVIDER_REASON


def inactive_route_reason(runtime_path: str) -> str | None:
    """Why a canonical route has no active provider, or None when its slot serves it.

    Read-only and provider-free. The NEAR TEE reason is the route's own slot's
    local (no-contact) block reason; Settings passes its live slot status to
    the same ``inference_block_reason`` precedence.
    """
    if not openrouter_retired():
        return None
    from .caller_context import canonical_route_spec
    from .configuration import (NEAR_TEE_PROVIDER_KIND, effective_workload_policy, near_tee_slot,
        near_tee_slot_block_reason, read_model_fabric_configuration, route_slot_for_task_class)
    try:
        configured = read_model_fabric_configuration()
        policy = effective_workload_policy(runtime_path)
    except Exception:
        # An unreadable policy is never a route (same as caller_context).
        return OPENROUTER_RETIRED_REASON
    from .configuration import OWN_SERVER_PROVIDER_KIND, own_server_route_block_reason, slot_provider
    near_ready = tuple(getattr(policy, "allowed_provider_kinds", ()) or ()) in (
        (NEAR_TEE_PROVIDER_KIND,), (OWN_SERVER_PROVIDER_KIND,))
    near_reason = None
    try:
        slot_name = route_slot_for_task_class(canonical_route_spec(runtime_path).task_class)
    except ValueError:
        slot_name = None
    if not near_ready and configured.status == "ready" and slot_name is not None:
        if slot_provider(configured, slot_name) == OWN_SERVER_PROVIDER_KIND:
            # ADR-040: the slot's own provider names the reason; never NEAR's.
            near_reason = own_server_route_block_reason(configured, slot_name)
        elif configured.near_tee is not None and near_tee_slot(configured, slot_name) is not None:
            near_reason = near_tee_slot_block_reason(configured, slot_name)
    return inference_block_reason(configured, near_tee_ready=near_ready, near_tee_reason=near_reason)


def inactive_route_label(reason: str) -> str:
    """Operator text for a route block; carries the stable code verbatim."""
    label = {OPENROUTER_RETIRED_REASON: OPENROUTER_RETIRED_LABEL,
        NO_ACTIVE_PROVIDER_REASON: NO_ACTIVE_PROVIDER_LABEL,
        NO_GOVERNED_ROUTE_REASON: NO_GOVERNED_ROUTE_LABEL,
        PROVIDER_POLICY_REVOKED_REASON: "Inference egress is revoked in Settings",
        NEAR_TEE_ROUTE_UNSUPPORTED_REASON: NEAR_TEE_ROUTE_UNSUPPORTED_LABEL,
    }.get(reason) or own_server_reason_label(reason) or "The NEAR TEE slot for this route is not ready — see Settings"
    return f"{label} ({reason})"


def retired_local_model_env_names(environ: Mapping[str, str] | None = None,
                                  env_file: Path | None = None) -> tuple[str, ...]:
    """Names of retired local-model variables that still carry a value (ADR-040).

    Looks at the process environment and the dotenv file this process's
    settings load. Returns names only; values are never returned or logged.
    Matching is case-insensitive, as settings loading is.
    """
    from config.settings import RETIRED_LOCAL_MODEL_ENV_NAMES, resolve_settings_env_file

    source = os.environ if environ is None else environ
    present = {str(name).upper() for name, value in source.items() if str(value or "").strip()}
    path = resolve_settings_env_file(source) if env_file is None else env_file
    try:
        if path is not None and path.is_file():
            import dotenv

            present |= {str(name).upper() for name, value in dotenv.dotenv_values(path).items()
                        if str(value or "").strip()}
    except (OSError, ValueError):
        # An unreadable dotenv file is reported by settings loading, not here;
        # the notice must never stop startup (UnicodeDecodeError is a ValueError).
        pass
    return tuple(name for name in RETIRED_LOCAL_MODEL_ENV_NAMES if name in present)


def log_retired_local_model_env(environ: Mapping[str, str] | None = None,
                                env_file: Path | None = None) -> tuple[str, ...]:
    """Log, by name only, each retired local-model variable that is still set.

    The variables are ignored: they never create a route. The own server,
    chosen per slot in Settings → Model, replaces them. It runs at startup
    and never raises: a failure to read the names only skips the notice.
    """
    try:
        names = retired_local_model_env_names(environ, env_file)
    except Exception:
        logging.getLogger(__name__).debug("retired local-model env check skipped", exc_info=True)
        return ()
    for name in names:
        logging.getLogger(__name__).warning(
            "%s is set but ignored: the env-driven local model path is retired (ADR-040). "
            "To run models on your own server, choose \"Your own server\" in Settings → Model.", name)
    return names
