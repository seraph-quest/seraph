"""The reviewed runtime parts of each connector provider (#1309, slice 5).

``CONNECTOR_PROVIDERS`` (``connectors.manifest``) says which connectors are
reviewed and where their manifests live. The routes also need, per
connector, the provider object (``read``, ``draft``, ``send``), its OAuth
endpoints for the cockpit's callback and the one transport every contact
crosses. ``CONNECTOR_RUNTIMES`` is that closed, reviewed table: an immutable
mapping, empty until a provider is reviewed (Slack is #1310). A connector
with a manifest but no runtime entry shows on the Accounts card and can be
disconnected, but cannot connect, read or send (``connector_runtime_missing``).

Nothing here decides authority: every call still goes through the binding,
connection, grant, approval and seam checks of the SDK modules.

Importing this module creates nothing: no task, timer, session or file.
"""
from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Callable, Mapping

from .sdk import ConnectorRefused, ConnectorRequest, ConnectorResponse, ConnectorTransport, OAuthEndpoints


@dataclass(frozen=True)
class ConnectorRuntimeEntry:
    """How one reviewed connector runs: built per call, never cached in the process."""
    # Builds the provider object (``connector_id``, ``manifest``, ``read``, ``draft``, ``send``).
    provider: Callable[[], Any]
    # The OAuth endpoints for one callback URL on the cockpit's own origin.
    endpoints: Callable[[str], OAuthEndpoints]
    # The one network boundary (``ConnectorTransport``).
    transport: Callable[[], ConnectorTransport]
    # Display only: the account label from the token answer's body (for example "nat@acme").
    account_label: Callable[[Any], Any] | None = None


# The closed, reviewed table. Tests replace it with fakes; no provider is reviewed yet.
CONNECTOR_RUNTIMES: Mapping[str, ConnectorRuntimeEntry] = MappingProxyType({})


def runtime_for(connector_id: str) -> ConnectorRuntimeEntry:
    entry = CONNECTOR_RUNTIMES.get(connector_id)
    if entry is None:
        raise ConnectorRefused("connector_runtime_missing")
    return entry


async def no_transport(_request: ConnectorRequest) -> ConnectorResponse:
    """A connector with no reviewed runtime contacts nothing (Disconnect still works locally)."""
    raise ConnectorRefused("connector_runtime_missing")


__all__ = ["CONNECTOR_RUNTIMES", "ConnectorRuntimeEntry", "no_transport", "runtime_for"]
