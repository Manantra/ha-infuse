"""UI discovery, manual setup and user-configurable polling/artwork options."""

from __future__ import annotations

import ipaddress
import logging
import re

import aiohttp
import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import TextSelector, TextSelectorConfig, TextSelectorType

from .api import InfuseClient
from .discovery import async_resolve_endpoint, async_resolve_host_ip, normalize_hostname
from .const import (
    CONF_CLEAR_TMDB_TOKEN, CONF_DISCOVERY_NAME, CONF_HOST, CONF_LANGUAGE,
    CONF_NAME, CONF_POLL_INTERVAL, CONF_PORT, CONF_SERVICE_HOSTNAME,
    CONF_TMDB_TOKEN,
    DEFAULT_POLL_INTERVAL, DOMAIN, LANGUAGES, default_language,
)
from .metadata import normalize_tmdb_token, tmdb_refuses_token
from .model import InfuseInvalidResponse
from .unicast_discovery import async_resolve_unicast

_LOGGER = logging.getLogger(__name__)


def _initial_artwork_options(user_input: dict) -> dict[str, str]:
    """Keep optional credentials out of connection data and empty config entries."""
    token = normalize_tmdb_token(user_input.get(CONF_TMDB_TOKEN))
    return {CONF_TMDB_TOKEN: token} if token else {}


async def _tmdb_token_errors(hass, user_input: dict) -> dict[str, str]:
    """Report a token that TMDB refuses instead of silently showing no posters."""
    token = normalize_tmdb_token(user_input.get(CONF_TMDB_TOKEN))
    if token and await tmdb_refuses_token(async_get_clientsession(hass), token):
        return {CONF_TMDB_TOKEN: "invalid_tmdb_token"}
    return {}


async def _same_host(first: str, second: str) -> bool:
    """Compare hosts, resolving a name only if the other side may be its address."""
    if first.casefold() == second.casefold():
        return True
    try:
        if ipaddress.ip_address(first) and ipaddress.ip_address(second):
            return False
    except ValueError:
        pass
    return await async_resolve_host_ip(first) == await async_resolve_host_ip(second)


def _device_name(service_name: str, hostname: str | None) -> str:
    """Name a device so that two phones of the same type can be told apart."""
    name = service_name.split("._infuse-np._tcp.")[0]
    host = (hostname or "").rstrip(".").removesuffix(".local")
    if not host or host.casefold() in name.casefold():
        return name
    # mDNS numbers namesakes by start order, so "(2)" would soon be wrong.
    return f"{re.sub(r' \(\d+\)$', '', name)} – {host}"


class InfuseConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Set up only actual Firecore Now Playing endpoints."""

    VERSION = 1

    def __init__(self) -> None:
        self._discovered: dict | None = None
        # Preserve the first advertised endpoint across form rendering and
        # retry submissions. Only _discovered's preview host/port may change.
        self._initial_discovered_endpoint: tuple[str, int] | None = None

    async def _test_connection(self, host: str, port: int) -> str | None:
        try:
            client = InfuseClient(async_get_clientsession(self.hass), host, port)
            await client.get_now_playing()
        except (aiohttp.ClientError, TimeoutError, OSError):
            return "cannot_connect"
        except (InfuseInvalidResponse, ValueError, TypeError):
            return "invalid_response"
        except Exception:
            _LOGGER.exception("Unexpected error while testing the Infuse connection")
            return "unknown"
        return None

    async def async_step_user(self, user_input: dict | None = None) -> FlowResult:
        """Manual fallback, especially useful when multicast is blocked."""
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            port = user_input[CONF_PORT]
            if not host or "/" in host or "://" in host:
                errors["base"] = "invalid_host"
            else:
                error = await self._test_connection(host, port)
                if error:
                    errors["base"] = error
                else:
                    if await self._endpoint_in_use(None, host, port):
                        return self.async_abort(reason="already_configured")
                    await self.async_set_unique_id(f"manual:{host.lower()}:{port}")
                    self._abort_if_unique_id_configured()
                    errors = await _tmdb_token_errors(self.hass, user_input)
                    if not errors:
                        # Another entry may have recovered onto it meanwhile.
                        if await self._endpoint_in_use(None, host, port):
                            return self.async_abort(reason="already_configured")
                        return self.async_create_entry(
                            title=user_input[CONF_NAME].strip() or "Infuse",
                            data={CONF_HOST: host, CONF_PORT: port},
                            options=_initial_artwork_options(user_input),
                        )
        port_key = (
            vol.Required(CONF_PORT, default=user_input[CONF_PORT])
            if user_input and CONF_PORT in user_input else vol.Required(CONF_PORT)
        )
        schema = vol.Schema({
            vol.Required(CONF_HOST, default=(user_input or {}).get(CONF_HOST, "")): cv.string,
            port_key: vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
            vol.Required(CONF_NAME, default=(user_input or {}).get(CONF_NAME, "Infuse")): cv.string,
            vol.Optional(CONF_TMDB_TOKEN): TextSelector(
                TextSelectorConfig(type=TextSelectorType.PASSWORD)
            ),
        })
        return self.async_show_form(
            step_id="user", data_schema=schema, errors=errors,
            description_placeholders={"tmdb_api_url": "https://www.themoviedb.org/settings/api"},
        )

    async def async_step_zeroconf(self, discovery_info) -> FlowResult:
        """Auto-discover service; port is ephemeral and must come from the SRV record."""
        host = discovery_info.host
        port = discovery_info.port
        service_name = discovery_info.name
        hostname = normalize_hostname(getattr(discovery_info, "hostname", None))
        name = _device_name(service_name, getattr(discovery_info, "hostname", None))
        found = {CONF_HOST: host, CONF_PORT: port, CONF_DISCOVERY_NAME: service_name}
        if hostname:
            found[CONF_SERVICE_HOSTNAME] = hostname

        known = self._find_discovered_entry(service_name, host, hostname)
        if known is not None:
            # The entry's update listener follows the new endpoint in place.
            self.hass.config_entries.async_update_entry(known, data={**known.data, **found})
            return self.async_abort(reason="already_configured")
        if await self._endpoint_in_use(None, host, port):
            return self.async_abort(reason="already_configured")

        namesake = await self.async_set_unique_id(f"service:{service_name.lower()}")
        if namesake is not None:
            # An entry without a service name was ignored, or manually moved to
            # another host. A late broadcast must not undo that choice.
            if not namesake.data.get(CONF_DISCOVERY_NAME) or not hostname:
                return self.async_abort(reason="already_configured")
            # Another device of the same type, e.g. a second iPhone.
            await self.async_set_unique_id(f"service:{service_name.lower()}@{hostname}")
            self._abort_if_unique_id_configured()
        self._discovered = {**found, CONF_NAME: name}
        self._initial_discovered_endpoint = (host, port)
        self.context["title_placeholders"] = {"name": name}
        return await self.async_step_confirm()

    def _find_discovered_entry(
        self, service_name: str, host: str, hostname: str | None,
    ) -> config_entries.ConfigEntry | None:
        """Find the entry of the announcing device, not of a namesake."""
        entries = [
            entry for entry in self._async_current_entries()
            if entry.data.get(CONF_DISCOVERY_NAME)
        ]
        for entry in entries:
            if hostname and entry.data.get(CONF_SERVICE_HOSTNAME) == hostname:
                return entry
        for entry in entries:
            if entry.data.get(CONF_HOST) == host:
                return entry
        loaded = getattr(self.hass, "data", {}).get(DOMAIN, {})
        for entry in entries:
            coordinator = loaded.get(entry.entry_id)
            online = coordinator is not None and coordinator.last_update_success
            # Entries from older versions have no host name yet. Follow the
            # service name only while the device is offline and may have moved.
            if (
                not entry.data.get(CONF_SERVICE_HOSTNAME) and not online
                and entry.data[CONF_DISCOVERY_NAME].lower() == service_name.lower()
            ):
                return entry
        return None

    async def async_step_confirm(self, user_input: dict | None = None) -> FlowResult:
        if not self._discovered:
            return self.async_abort(reason="not_supported")
        errors: dict[str, str] = {}
        info = self._discovered
        # Home Assistant can retain a stale Bonjour announcement after Infuse
        # restarts on a new ephemeral port. Ask ONLY the discovered device's
        # original host for its exact DNS-SD SRV record first. On HAOS virtual
        # machines this can be fresher than a multicast/HA cached record.
        if self._initial_discovered_endpoint is None:
            # Also support a confirmation step re-entered directly (e.g. in
            # tests or after a restored flow) without re-running Zeroconf.
            self._initial_discovered_endpoint = info[CONF_HOST], info[CONF_PORT]
        original = self._initial_discovered_endpoint
        direct = await async_resolve_unicast(info[CONF_DISCOVERY_NAME], original[0])
        fresh = None
        if direct is None:
            fresh = await async_resolve_endpoint(
                self.hass, info[CONF_DISCOVERY_NAME], original[0], fresh=True,
                hostname=info.get(CONF_SERVICE_HOSTNAME),
            )
        preferred = direct or fresh or original
        info[CONF_HOST], info[CONF_PORT] = preferred

        if user_input is not None:
            # Confirm using the current endpoint, not just a cached mDNS port.
            # If the direct record was stale too, try a fresh multicast record
            # before reporting that the API cannot be reached. Every candidate
            # must respond to GET /nowplaying before the config is created.
            error = await self._test_connection(*preferred)
            if error and direct is not None:
                fresh = await async_resolve_endpoint(
                    self.hass, info[CONF_DISCOVERY_NAME], original[0], fresh=True,
                    hostname=info.get(CONF_SERVICE_HOSTNAME),
                )
                if fresh is not None and fresh != preferred:
                    fresh_error = await self._test_connection(*fresh)
                    if not fresh_error:
                        preferred = fresh
                        error = None
            if error and original not in {preferred, fresh}:
                original_error = await self._test_connection(*original)
                if not original_error:
                    preferred = original
                    error = None
            if error:
                errors["base"] = error
            else:
                errors = await _tmdb_token_errors(self.hass, user_input)
            if not errors:
                if await self._endpoint_in_use(None, *preferred):
                    return self.async_abort(reason="already_configured")
                info[CONF_HOST], info[CONF_PORT] = preferred
                return self.async_create_entry(
                    title=info[CONF_NAME],
                    data=info,
                    options=_initial_artwork_options(user_input),
                )
        # Step titles and descriptions use description_placeholders; the discovery
        # flow's title_placeholders only apply to the flow title in the UI.
        return self.async_show_form(
            step_id="confirm",
            data_schema=vol.Schema({
                vol.Optional(CONF_TMDB_TOKEN): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                ),
            }),
            errors=errors,
            description_placeholders={
                "name": self._discovered[CONF_NAME],
                "host": self._discovered[CONF_HOST],
                "port": str(self._discovered[CONF_PORT]),
                "tmdb_api_url": "https://www.themoviedb.org/settings/api",
            },
        )

    async def _endpoint_in_use(self, entry_id: str | None, host: str, port: int) -> bool:
        """Reject a device claimed by another entry, including a recovered port.

        Pass entry_id=None to check every entry when adding a new device.

        Bonjour recovery updates the live client's endpoint independently of
        its saved config entry. Check both to avoid binding two entries to one
        Infuse player after a port change.
        """
        loaded = getattr(self.hass, "data", {}).get(DOMAIN, {})
        used = [
            (current.data.get(CONF_HOST, ""), current.data.get(CONF_PORT))
            for current in self._async_current_entries() if current.entry_id != entry_id
        ]
        used += [
            coordinator.client.endpoint
            for other_id, coordinator in loaded.items() if other_id != entry_id
        ]
        for used_host, used_port in used:
            if used_port == port and await _same_host(used_host, host):
                return True
        return False

    async def async_step_reconfigure(self, user_input: dict | None = None) -> FlowResult:
        """Update a validated endpoint without replacing the config entry/entities.

        Keep the existing unique ID: Infuse's read-only API has no stable
        hardware identifier to derive a different one safely. On a manual
        host change, clear the former Bonjour name so it cannot redirect the
        entry back to a different Apple TV after DHCP changes.
        """
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            port = user_input[CONF_PORT]
            if not host or "/" in host or "://" in host:
                errors["base"] = "invalid_host"
            elif await self._endpoint_in_use(entry.entry_id, host, port):
                errors["base"] = "already_configured"
            else:
                error = await self._test_connection(host, port)
                if error:
                    errors["base"] = error
                elif await self._endpoint_in_use(entry.entry_id, host, port):
                    # Discovery may rebind another coordinator while awaiting
                    # the network validation. Check again before persisting.
                    errors["base"] = "already_configured"
                else:
                    if entry.unique_id is not None:
                        await self.async_set_unique_id(entry.unique_id)
                        self._abort_if_unique_id_mismatch()
                    data = dict(entry.data)
                    data.update({CONF_HOST: host, CONF_PORT: port})
                    if host.casefold() != entry.data[CONF_HOST].casefold():
                        data.pop(CONF_DISCOVERY_NAME, None)
                        data.pop(CONF_SERVICE_HOSTNAME, None)
                    # async_update_and_abort notifies the existing update
                    # listener which reloads the entry exactly once. Do not
                    # also call async_update_reload_and_abort (HA 2026.12).
                    return self.async_update_and_abort(entry, data=data)
        schema = vol.Schema({
            vol.Required(CONF_HOST, default=(user_input or {}).get(
                CONF_HOST, entry.data[CONF_HOST],
            )): cv.string,
            vol.Required(CONF_PORT, default=(user_input or {}).get(
                CONF_PORT, entry.data[CONF_PORT],
            )): vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
        })
        return self.async_show_form(step_id="reconfigure", data_schema=schema, errors=errors)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: config_entries.ConfigEntry):
        return InfuseOptionsFlow()


class InfuseOptionsFlow(config_entries.OptionsFlow):
    """A blank password field leaves an existing TMDB token untouched."""

    async def async_step_init(self, user_input: dict | None = None) -> FlowResult:
        errors: dict[str, str] = {}
        if user_input is not None and not user_input.get(CONF_CLEAR_TMDB_TOKEN):
            errors = await _tmdb_token_errors(self.hass, user_input)
        if user_input is not None and not errors:
            options = dict(self.config_entry.options)
            options[CONF_POLL_INTERVAL] = user_input[CONF_POLL_INTERVAL]
            options[CONF_LANGUAGE] = user_input[CONF_LANGUAGE]
            if user_input.get(CONF_CLEAR_TMDB_TOKEN):
                options.pop(CONF_TMDB_TOKEN, None)
            else:
                # Password fields are deliberately empty on reopen. A blank
                # or whitespace-only value must never remove a saved token.
                supplied_token = normalize_tmdb_token(user_input.get(CONF_TMDB_TOKEN))
                if supplied_token:
                    options[CONF_TMDB_TOKEN] = supplied_token
            return self.async_create_entry(title="", data=options)
        options = self.config_entry.options
        shown = {**options, **(user_input or {})}
        schema = vol.Schema({
            vol.Required(CONF_POLL_INTERVAL, default=shown.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL)):
                vol.All(vol.Coerce(int), vol.Range(min=2, max=120)),
            vol.Required(CONF_LANGUAGE, default=shown.get(CONF_LANGUAGE) or default_language(self.hass.config.language)):
                vol.In(LANGUAGES),
            vol.Optional(CONF_TMDB_TOKEN): TextSelector(
                TextSelectorConfig(type=TextSelectorType.PASSWORD)
            ),
            vol.Optional(CONF_CLEAR_TMDB_TOKEN, default=False): cv.boolean,
        })
        return self.async_show_form(
            step_id="init",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                "tmdb_status": "✓" if bool(options.get(CONF_TMDB_TOKEN)) else "✗",
                "tmdb_api_url": "https://www.themoviedb.org/settings/api",
            },
        )
