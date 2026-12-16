"""Shared Tailscale Serve HTTPS transport validation for native edges."""

from __future__ import annotations

from ipaddress import ip_address, ip_network
import re

TAILNET_V4 = ip_network("100.64.0.0/10")
TAILNET_V6 = ip_network("fd7a:115c:a1e0::/48")
_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def is_tailscale_hostname(host: str | None) -> bool:
    """Return True for a valid ``<node>.<tailnet>.ts.net`` hostname."""
    normalized = str(host or "").strip().lower()
    if normalized.endswith("."):
        normalized = normalized[:-1]
    if not normalized or len(normalized) > 253:
        return False
    labels = normalized.split(".")
    if len(labels) < 4 or labels[-2:] != ["ts", "net"]:
        return False
    return all(_HOST_LABEL.fullmatch(label) for label in labels[:-2])


def is_tailscale_https_transport(*, scheme: str, host: str, peer: str | None) -> bool:
    """Require Tailscale Serve HTTPS (``https://<node>.<tailnet>.ts.net``) from a tailnet peer."""
    if scheme != "https" or not is_tailscale_hostname(host):
        return False
    try:
        address = ip_address(peer or "")
    except ValueError:
        return False
    if address.version == 4:
        return address in TAILNET_V4
    return address in TAILNET_V6 or (
        address.ipv4_mapped is not None and address.ipv4_mapped in TAILNET_V4
    )
