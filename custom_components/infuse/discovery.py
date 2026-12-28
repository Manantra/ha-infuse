"""Resolve Infuse's ephemeral Bonjour HTTP endpoint.

Azeroconf discoveries can remain in a config flow after Infuse has restarted.
Always resolve the service again rather than relying on its original SRV port.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
from typing import NamedTuple

_LOGGER = logging.getLogger(__name__)
SERVICE_TYPE = "_infuse-np._tcp.local."


class ResolvedService(NamedTuple):
    """Where an Infuse service runs and which device announced it."""

    endpoint: tuple[str, int]
    hostname: str | None


def normalize_hostname(hostname: str | None) -> str | None:
    """Compare mDNS host names without case or trailing dot."""
    return (hostname or "").rstrip(".").casefold() or None


def _endpoint_from_service(info, preferred_host: str | None) -> tuple[str, int] | None:
    """Prefer the currently configured address, otherwise a usable IPv4 address."""
    if info is None or not isinstance(info.port, int) or not 1 <= info.port <= 65535:
        return None
    addresses = info.parsed_addresses()
    if preferred_host in addresses:
        host = preferred_host
    else:
        host = next(
            (address for address in addresses if ipaddress.ip_address(address).version == 4),
            None,
        )
    if not host:
        return None
    return host, info.port


async def async_resolve_host_ip(host: str) -> str:
    """Return the IPv4 address of a manually entered host name.

    Bonjour and unicast DNS-SD only deal in addresses. An address or a name
    that cannot be resolved is returned unchanged.
    """
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        pass
    try:
        found = await asyncio.get_running_loop().getaddrinfo(
            host, None, family=socket.AF_INET, type=socket.SOCK_STREAM,
        )
    except (OSError, UnicodeError):
        return host
    return found[0][4][0] if found else host


async def async_resolve_endpoint(
    hass, service_name: str, preferred_host: str | None = None, *, fresh: bool = False,
    hostname: str | None = None,
) -> tuple[str, int] | None:
    """Return only the endpoint, or None if another device owns the name.

    `fresh` is accepted for caller compatibility only.
    """
    resolved = await async_resolve_service(hass, service_name, preferred_host)
    if resolved is None:
        return None
    if hostname and resolved.hostname != hostname and resolved.endpoint[0] != preferred_host:
        return None
    return resolved.endpoint


async def async_resolve_service(
    hass, service_name: str, preferred_host: str | None = None,
) -> ResolvedService | None:
    """Look up an Infuse SRV record via Home Assistant's shared Zeroconf.

    Never open a private
    `AsyncZeroconf()` here: inside HA it wraps the shared instance, so it gives
    no fresher answer, and closing it stops Zeroconf for every integration.
    Stale records are covered by the unicast SRV lookup in unicast_discovery.py.
    """
    if not service_name.lower().endswith("." + SERVICE_TYPE):
        return None
    try:
        from homeassistant.components import zeroconf as ha_zeroconf

        aiozc = await ha_zeroconf.async_get_async_instance(hass)
        info = await aiozc.async_get_service_info(SERVICE_TYPE, service_name, timeout=3000)
    except Exception as exc:  # Network lookup must not abort the config flow
        _LOGGER.debug("Unable to resolve Infuse Bonjour service %s: %s", service_name, exc)
        return None
    endpoint = _endpoint_from_service(info, preferred_host)
    if endpoint is None:
        return None
    return ResolvedService(endpoint, normalize_hostname(getattr(info, "server", None)))
