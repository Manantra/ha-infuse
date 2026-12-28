"""Privacy-safe diagnostics; never export credentials or watched titles."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.loader import async_get_integration

from .const import DOMAIN


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: ConfigEntry) -> dict:
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    integration = await async_get_integration(hass, DOMAIN)
    if coordinator is None:
        # A disabled or failed entry has no coordinator.
        return {
            "integration_version": integration.version,
            "port": entry.data.get("port"),
            "discovered": "discovery_name" in entry.data,
            "connected": False,
        }
    snapshot = coordinator.data
    return {
        "integration_version": integration.version,
        # Titles contain the host name, often with the owner's first name.
        "name": "[redacted]",
        "host": "[redacted]",
        "port": entry.data.get("port"),
        "active_port": coordinator.client.endpoint[1],
        "endpoint_changes": coordinator.endpoint_changes,
        "last_bonjour_resolution": coordinator.last_resolution,
        "recovery_attempts": coordinator.recovery_attempts,
        "last_connection_error": coordinator.last_connection_error,
        "last_successful_contact": coordinator.last_successful_contact,
        "service_name_changed": bool(
            coordinator._service_name
            and coordinator._service_name != entry.data.get("discovery_name")
        ),
        "discovered": "discovery_name" in entry.data,
        "service_hostname_known": coordinator._service_hostname is not None,
        "poll_interval": coordinator.update_interval.total_seconds(),
        "tmdb_configured": bool(entry.options.get("tmdb_token")),
        "connected": coordinator.last_update_success,
        "playback_state": snapshot.state if snapshot else None,
        "has_item": bool(snapshot and snapshot.item),
        "has_artwork": bool(snapshot and snapshot.artwork_url),
        "artwork_cache_entries": len(coordinator._artwork_cache),
        "pending_artwork_lookups": len(coordinator._artwork_tasks),
        "latency_ms": snapshot.latency_ms if snapshot else None,
    }
