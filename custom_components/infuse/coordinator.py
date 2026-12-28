"""Centralized LAN polling, optional artwork enrichment, and state events."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import logging
from time import monotonic

import aiohttp
from zeroconf import ServiceStateChange
from zeroconf.asyncio import AsyncServiceBrowser

from homeassistant.components import zeroconf as ha_zeroconf
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import InfuseClient
from .discovery import SERVICE_TYPE, async_resolve_host_ip, async_resolve_service
from .unicast_discovery import async_discover_unicast_services, async_resolve_unicast
from .const import (
    CONF_DISCOVERY_NAME, CONF_HOST, CONF_LANGUAGE, CONF_PORT, CONF_SERVICE_HOSTNAME,
    CONF_TMDB_TOKEN,
    DOMAIN, default_language,
    EVENT_MEDIA_CHANGED, EVENT_PLAYBACK_FINISHED, EVENT_PLAYBACK_IDLE, EVENT_PLAYBACK_PAUSED,
    EVENT_PLAYBACK_RESUMED, EVENT_PLAYBACK_STARTED, EVENT_STATE_CHANGED,
    FINISHED_MAX_GAP_SECONDS, FINISHED_PERCENT,
)
from .metadata import fetch_tmdb_artwork
from .model import InfuseInvalidResponse, Playback

_LOGGER = logging.getLogger(__name__)
_ARTWORK_CACHE_LIMIT = 64
_MAX_PENDING_ARTWORK = 4


class InfuseCoordinator(DataUpdateCoordinator[Playback]):
    """Exactly one HTTP poll per device; all entities share its snapshot."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, client: InfuseClient,
        session: aiohttp.ClientSession, interval: int,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{entry.entry_id}",
            update_interval=timedelta(seconds=interval),
            always_update=False,
        )
        self.entry = entry
        self.client = client
        self.session = session
        self._artwork_cache: OrderedDict[
            tuple[str, str, str], tuple[float, str | None]
        ] = OrderedDict()
        self._artwork_tasks: dict[tuple[str, str, str], asyncio.Task[None]] = {}
        self._last_rediscovery = float("-inf")
        self._bonjour_browser: AsyncServiceBrowser | None = None
        self._bonjour_task = None
        self._bonjour_pending: set[str] = set()
        # Bonjour can re-register a different instance name when Infuse resumes.
        # Keep the last validated name without modifying the HA config entry.
        self._service_name: str | None = entry.data.get(CONF_DISCOVERY_NAME)
        self._service_hostname: str | None = entry.data.get(CONF_SERVICE_HOSTNAME)
        # Services currently announced by any Infuse device on the network.
        self._announced_services: set[str] = set()
        self._loaded_settings = self._entry_settings()
        self._unloading = False
        # Cleared by async_first_refresh while Home Assistant is setting up.
        self._recovery_enabled = True
        self.endpoint_changes = 0
        self.last_resolution = "not_attempted"
        self.recovery_attempts = 0
        self.last_connection_error: str | None = None
        self.last_successful_contact: str | None = None
        # When the current position was read. Artwork may refresh the snapshot
        # later without a newer position.
        self.position_measured_at: datetime | None = None

    def _update_endpoint(self, endpoint: tuple[str, int]) -> bool:
        """Use the new Bonjour endpoint without resetting the HA device."""
        if endpoint == self.client.endpoint:
            return False
        previous = self.client.endpoint
        self.client.update_endpoint(*endpoint)
        self.endpoint_changes += 1
        _LOGGER.info("Infuse Bonjour endpoint changed: port %s -> %s", previous[1], endpoint[1])
        return True

    def _entry_settings(self) -> tuple[str, dict]:
        """Entry values that only a reload can apply."""
        return self.entry.title, dict(self.entry.options)

    async def async_follow_entry_endpoint(self) -> bool:
        """Apply a changed host or port in place; return False if a reload is needed.

        A reload would briefly make all entities unavailable and forget the
        previous snapshot, which loses the next playback event.
        """
        if self._entry_settings() != self._loaded_settings:
            return False
        self._service_name = self.entry.data.get(CONF_DISCOVERY_NAME)
        self._service_hostname = self.entry.data.get(CONF_SERVICE_HOSTNAME)
        endpoint = self.entry.data[CONF_HOST], self.entry.data[CONF_PORT]
        if endpoint == self.client.endpoint:
            return True
        before = self.client.endpoint

        def is_current() -> bool:
            """False once a newer entry update, recovery or announcement won."""
            return self.client.endpoint == before and endpoint == (
                self.entry.data[CONF_HOST], self.entry.data[CONF_PORT],
            )

        reachable = await self._async_probe_endpoint(
            endpoint, "config_entry", set(), is_current=is_current,
        )
        if reachable is None:
            if not is_current():
                return True
            if self.last_update_success:
                # A stale announcement must not replace a working endpoint.
                return True
            self._update_endpoint(endpoint)
        await self.async_refresh()
        return True

    def _is_own_service(
        self, name: str, address: str, hostname: str | None, own_address: str,
    ) -> bool:
        """Tell this device's announcement from a namesake's.

        Two iPhones are both called "Infuse (iPhone)", so the service name
        alone proves nothing. The same host name or address does.
        """
        if hostname is not None and hostname == self._service_hostname:
            return True
        if address == own_address:
            # Same address, new name: renamed, unless the router gave the
            # address to a device that has its own entry.
            return hostname is None or not any(
                other.data.get(CONF_SERVICE_HOSTNAME) == hostname
                for other in self.hass.config_entries.async_entries(DOMAIN)
                if other.entry_id != self.entry.entry_id
            )
        # Entries from older versions have no host name yet. A working device
        # has not moved; an offline one may have, so follow its name as before.
        return (
            self._service_hostname is None and not self.last_update_success
            and self._service_name is not None
            and name.casefold() == self._service_name.casefold()
        )

    def _remember_service(self, name: str, hostname: str | None) -> None:
        """Keep the verified identity, also across restarts for discovered devices."""
        self._service_name = name
        if hostname is None:
            return
        self._service_hostname = hostname
        data = self.entry.data
        if CONF_DISCOVERY_NAME not in data or (
            data[CONF_DISCOVERY_NAME], data.get(CONF_SERVICE_HOSTNAME)
        ) == (name, hostname):
            return
        host, port = self.client.endpoint
        self.hass.config_entries.async_update_entry(self.entry, data={
            **data, CONF_HOST: host, CONF_PORT: port,
            CONF_DISCOVERY_NAME: name, CONF_SERVICE_HOSTNAME: hostname,
        })

    async def async_start_bonjour_updates(self) -> None:
        """Track Infuse after foregrounding, including manually added devices."""
        try:
            aiozc = await ha_zeroconf.async_get_async_instance(self.hass)
            self._bonjour_browser = AsyncServiceBrowser(
                aiozc.zeroconf, SERVICE_TYPE, handlers=[self._on_bonjour_change],
            )
        except (OSError, RuntimeError, ValueError) as exc:
            _LOGGER.debug("Cannot subscribe to Infuse Bonjour updates: %s", exc)
            self.last_resolution = "browser_unavailable"

    def _on_bonjour_change(self, zeroconf, service_type, name, state_change) -> None:
        """Browser callbacks run in the HA event loop, never in an HTTP poll."""
        if self._unloading:
            return
        if state_change is ServiceStateChange.Removed:
            self._announced_services.discard(name)
            return
        self._announced_services.add(name)
        # A resumed app may advertise a new instance name. Resolve only
        # _infuse-np services, and require the original host for renamed ones.
        self._bonjour_pending.add(name)
        if self._bonjour_task is None or self._bonjour_task.done():
            self._bonjour_task = self.hass.async_create_task(self._async_apply_bonjour_update())

    async def _async_apply_bonjour_update(self) -> None:
        """Validate new Bonjour announcements before refreshing HA entities.

        Drain pending names instead of dropping notifications arriving while a
        slow DNS resolution or HTTP validation is in progress.
        """
        names = self._bonjour_pending or ({self._service_name} if self._service_name else set())
        self._bonjour_pending = set()
        while names and not self._unloading:
            for name in sorted(names):
                if self._unloading:
                    return
                before = self.client.endpoint
                address = await async_resolve_host_ip(before[0])
                resolved = await async_resolve_service(self.hass, name, address)
                if resolved is None or not self._is_own_service(
                    name, resolved.endpoint[0], resolved.hostname, address,
                ):
                    continue
                endpoint = self._keep_hostname(address, resolved.endpoint)
                same_service = bool(
                    self._service_name and name.casefold() == self._service_name.casefold()
                )
                if endpoint == self.client.endpoint and same_service and self.last_update_success:
                    self._remember_service(name, resolved.hostname)
                    continue
                try:
                    await InfuseClient(self.session, *endpoint).get_now_playing()
                except (aiohttp.ClientError, TimeoutError, OSError, ValueError, InfuseInvalidResponse):
                    _LOGGER.debug("Ignoring unreachable Infuse Bonjour service %s", name)
                    continue
                if self.client.endpoint != before:
                    # Superseded while validating; look this service up again.
                    self._bonjour_pending.add(name)
                    continue
                changed = self._update_endpoint(endpoint)
                if not self._unloading:
                    self._remember_service(name, resolved.hostname)
                    self.last_resolution = "bonjour_event"
                    if changed or not self.last_update_success:
                        await self.async_request_refresh()
            names = self._bonjour_pending
            self._bonjour_pending = set()

    def async_stop_bonjour_updates(self) -> None:
        """Dispose of the subscription when the config entry is unloaded."""
        self._unloading = True
        if self._bonjour_task and not self._bonjour_task.done():
            self._bonjour_task.cancel()
        for task in self._artwork_tasks.values():
            task.cancel()
        if self._bonjour_browser is not None:
            browser = self._bonjour_browser
            self._bonjour_browser = None
            self.hass.async_create_task(browser.async_cancel())

    def _keep_hostname(
        self, address: str | None, endpoint: tuple[str, int] | None,
    ) -> tuple[str, int] | None:
        """Map the configured host's own address back to its configured name."""
        if endpoint is not None and endpoint[0] == address:
            return self.client.endpoint[0], endpoint[1]
        return endpoint

    async def _async_probe_endpoint(
        self, endpoint: tuple[str, int] | None, resolution: str,
        tried: set[tuple[str, int]], address: str | None = None,
        *, is_current: Callable[[], bool] | None = None,
    ) -> Playback | None:
        """Probe candidate independently; never replace a working endpoint with a stale one.

        Several tasks may probe at once. is_current tells whether this result
        is still wanted or was superseded while waiting for the network.
        """
        endpoint = self._keep_hostname(address, endpoint)
        if endpoint is None or endpoint in tried:
            return None
        tried.add(endpoint)
        try:
            playback = await InfuseClient(self.session, *endpoint).get_now_playing()
        except (aiohttp.ClientError, TimeoutError, OSError, ValueError, InfuseInvalidResponse):
            return None
        if is_current is not None and not is_current():
            return None
        self._update_endpoint(endpoint)
        self.last_resolution = resolution
        return playback

    async def async_first_refresh(self) -> None:
        """Poll once during setup, leaving slow recovery to the background.

        Searching for a sleeping device takes up to ~15 seconds and would
        otherwise delay Home Assistant's startup for every offline device.
        """
        self._recovery_enabled = False
        try:
            await self.async_refresh()
        finally:
            self._recovery_enabled = True
        if not self.last_update_success:
            self.entry.async_create_background_task(
                self.hass, self.async_refresh(), f"{self.name}_initial_recovery",
            )

    async def _async_recover(self, original_error: Exception) -> Playback:
        """Follow fresh Infuse registrations after background/foreground cycles.

        Start with HA's shared Bonjour, then the paired host's unicast SRV.
        Finally ask that same host for PTR records in case the DNS-SD instance
        was renamed or this entry was originally configured by hand.
        """
        if not self._recovery_enabled or monotonic() - self._last_rediscovery < 15:
            raise UpdateFailed(
                f"Unable to contact Infuse Now Playing API: {type(original_error).__name__}"
            ) from original_error
        self._last_rediscovery = monotonic()
        self.recovery_attempts += 1
        failed = self.client.endpoint
        tried: set[tuple[str, int]] = {failed}

        def is_current() -> bool:
            return self.client.endpoint == failed

        host = await async_resolve_host_ip(self.client.endpoint[0])
        service = self._service_name
        # Phones of the same type swap names depending on which starts first, so
        # look for this device's host under every announced name. One lookup per
        # name: HA has a single shared Zeroconf, asking twice only costs time.
        names = [service] if service else []
        names += sorted(self._announced_services - set(names))
        found = await asyncio.gather(
            *(async_resolve_service(self.hass, name, host) for name in names)
        )
        address_taken = False
        for name, resolved in zip(names, found, strict=True):
            if resolved is None:
                continue
            if not self._is_own_service(name, resolved.endpoint[0], resolved.hostname, host):
                address_taken |= resolved.endpoint[0] == host
                continue
            playback = await self._async_probe_endpoint(
                resolved.endpoint, "home_assistant", tried, host, is_current=is_current,
            )
            if playback is not None:
                self._remember_service(name, resolved.hostname)
                return playback
        if address_taken:
            # Another configured device has this address now. Asking the
            # address directly would only find that device again.
            self.last_resolution = "address_used_by_other_device"
            raise UpdateFailed(
                "The address now belongs to another Infuse device"
            ) from original_error
        if service:
            # A direct SRV query also works on HAOS installations that miss
            # multicast responses after Infuse changes its ephemeral port.
            endpoint = await async_resolve_unicast(service, host)
            playback = await self._async_probe_endpoint(
                endpoint, "direct_unicast", tried, host, is_current=is_current,
            )
            if playback is not None:
                return playback

        # Ask *only the already paired device* if it now publishes an Infuse
        # service under another DNS-SD name. This also supports manual setup,
        # where there was never an original service name to resolve.
        for name in await async_discover_unicast_services(host):
            if self._unloading:
                break
            endpoint = await async_resolve_unicast(name, host)
            playback = await self._async_probe_endpoint(
                endpoint, "direct_ptr_unicast", tried, host, is_current=is_current,
            )
            if playback is not None:
                self._service_name = name
                return playback
        if not is_current():
            # Bonjour or the config entry supplied a newer endpoint meanwhile.
            playback = await self._async_probe_endpoint(
                self.client.endpoint, self.last_resolution, set(),
            )
            if playback is not None:
                return playback
        self.last_resolution = "no_reachable_new_endpoint"
        raise UpdateFailed(
            f"Unable to contact Infuse Now Playing API: {type(original_error).__name__}"
        ) from original_error

    async def _async_poll(self) -> Playback:
        """Poll once, repeating a single dropped request on a working device.

        One lost response would otherwise mark every entity unavailable until
        the next poll and re-trigger "to: playing" automations. A refused
        connection means the listener is gone, so go straight to recovery.
        """
        try:
            return await self.client.get_now_playing()
        except aiohttp.ClientConnectorError:
            raise
        except (aiohttp.ClientError, TimeoutError, OSError):
            if self.data is None or not self.last_update_success:
                raise
        return await self.client.get_now_playing()

    async def _async_update_data(self) -> Playback:
        previous = self.data
        try:
            current = await self._async_poll()
        except (aiohttp.ClientError, TimeoutError, OSError, ValueError, InfuseInvalidResponse) as exc:
            self.last_connection_error = type(exc).__name__
            current = await self._async_recover(exc)
        else:
            # A listener can return on the original port without a new Bonjour
            # announcement after Infuse is foregrounded again.
            if self.last_connection_error is not None:
                self.last_resolution = "original_port_recovered"
        self.last_connection_error = None
        measured_before = self.position_measured_at
        self.position_measured_at = datetime.now(timezone.utc)
        self.last_successful_contact = self.position_measured_at.isoformat(timespec="seconds")

        # Playback and automation events must not wait for optional TMDB HTTP.
        # Cached covers are applied synchronously; misses run in background.
        item = current.item
        token: str = self.entry.options.get(CONF_TMDB_TOKEN, "")
        if item and token and item.tmdb_id:
            language: str = (
                self.entry.options.get(CONF_LANGUAGE) or default_language(self.hass.config.language)
            )
            cache_key = (item.kind, item.tmdb_id, language)
            cached = self._artwork_cache.get(cache_key)
            if cached is not None and cached[0] > monotonic():
                self._artwork_cache.move_to_end(cache_key)
                current = replace(current, artwork_url=cached[1])
            else:
                self._artwork_cache.pop(cache_key, None)
                if (
                    not self._unloading
                    and cache_key not in self._artwork_tasks
                    and len(self._artwork_tasks) < _MAX_PENDING_ARTWORK
                ):
                    task = self.hass.async_create_task(
                        self._async_fetch_artwork(cache_key, item, token, language)
                    )
                    # HA may run tasks eagerly. A coroutine that completes
                    # without suspending (e.g. invalid TMDB ID) already ran
                    # its cache update before async_create_task returned.
                    # Never register that completed task as pending.
                    if not task.done():
                        self._artwork_tasks[cache_key] = task
                        task.add_done_callback(
                            lambda finished, key=cache_key: self._remove_artwork_task(key, finished)
                        )

        if previous is not None:
            gap = (
                (self.position_measured_at - measured_before).total_seconds()
                if measured_before else 0.0
            )
            self._emit_events(previous, current, gap)
        return current

    def _remove_artwork_task(
        self, cache_key: tuple[str, str, str], finished: asyncio.Task[None],
    ) -> None:
        """Remove only the completed task, not any newer lookup for this ID."""
        if self._artwork_tasks.get(cache_key) is finished:
            self._artwork_tasks.pop(cache_key, None)

    async def _async_fetch_artwork(
        self, cache_key: tuple[str, str, str], item, token: str, language: str,
    ) -> None:
        """Enrich only the still-current media; never block playback polling.

        Pending lookups are bounded and canceled on unload. Stale results may
        populate the small TTL cache, but cannot overwrite a different title
        or resurrect an unavailable coordinator. TMDB failures are optional.
        """
        try:
            artwork = await fetch_tmdb_artwork(self.session, token, item, language)
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            _LOGGER.debug("Optional TMDB artwork lookup failed: %s", type(exc).__name__)
            artwork = None
        if self._unloading:
            return
        ttl = 12 * 3600 if artwork else 300
        self._artwork_cache[cache_key] = (monotonic() + ttl, artwork)
        self._artwork_cache.move_to_end(cache_key)
        while len(self._artwork_cache) > _ARTWORK_CACHE_LIMIT:
            self._artwork_cache.popitem(last=False)
        snapshot = self.data
        if (
            artwork is not None
            and self.last_update_success
            and snapshot is not None
            and snapshot.item is not None
            and snapshot.item.identity == item.identity
            and snapshot.artwork_url != artwork
        ):
            self.async_set_updated_data(replace(snapshot, artwork_url=artwork))

    def _emit_events(self, previous: Playback, current: Playback, gap: float = 0.0) -> None:
        old_item = previous.item.identity if previous.item else None
        new_item = current.item.identity if current.item else None
        context = {
            "config_entry_id": self.entry.entry_id,
            "device_name": self.entry.title,
            "state": current.state,
            "title": current.item.title if current.item else None,
            "series_title": current.item.series_title if current.item else None,
            "tmdb_id": current.item.tmdb_id if current.item else None,
        }
        # Stopping clears the title, so also say what was playing before.
        old = previous.item
        before = {
            "title": old.title if old else None,
            "series_title": old.series_title if old else None,
            "tmdb_id": old.tmdb_id if old else None,
        }
        context.update({f"previous_{key}": value for key, value in before.items()})
        if (
            old is not None and old_item != new_item
            and (previous.progress or 0) >= FINISHED_PERCENT
            and gap <= FINISHED_MAX_GAP_SECONDS
        ):
            self.hass.bus.async_fire(EVENT_PLAYBACK_FINISHED, {
                "config_entry_id": self.entry.entry_id,
                "device_name": self.entry.title,
                **before,
                "kind": old.kind, "season": old.season, "episode": old.episode,
                "progress": previous.progress,
            })
        if old_item != new_item:
            self.hass.bus.async_fire(EVENT_MEDIA_CHANGED, context)
        if previous.state == current.state:
            return
        self.hass.bus.async_fire(
            EVENT_STATE_CHANGED,
            {**context, "previous_state": previous.state},
        )
        if current.state == "idle":
            specific = EVENT_PLAYBACK_IDLE
        elif current.state == "paused":
            specific = EVENT_PLAYBACK_PAUSED
        elif previous.state == "paused":
            specific = EVENT_PLAYBACK_RESUMED
        else:
            specific = EVENT_PLAYBACK_STARTED
        self.hass.bus.async_fire(specific, context)
