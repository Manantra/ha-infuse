"""Regressions reproduced against real Home Assistant Core with a mocked Infuse API."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
from homeassistant.const import EVENT_STATE_CHANGED
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.infuse.model import InfuseItem, Playback

BASE = "custom_components.infuse."
API = BASE + "api.InfuseClient.get_now_playing"
SERVICE = "Living Room._infuse-np._tcp.local."
MOVIE = InfuseItem(kind="movie", tmdb_id="1", title="Demo")
IDLE = Playback("idle", None, None, None)


@pytest.fixture(autouse=True)
def no_network():
    """Keep every Bonjour and DNS-SD lookup off the real network."""
    with (
        patch(BASE + "coordinator.InfuseCoordinator.async_start_bonjour_updates", new_callable=AsyncMock),
        patch(BASE + "coordinator.async_resolve_endpoint", new_callable=AsyncMock, return_value=None),
        patch(BASE + "coordinator.async_resolve_unicast", new_callable=AsyncMock, return_value=None),
        patch(BASE + "coordinator.async_discover_unicast_services", new_callable=AsyncMock, return_value=()),
        patch(BASE + "config_flow.async_resolve_unicast", new_callable=AsyncMock, return_value=None),
        patch(BASE + "config_flow.async_resolve_endpoint", new_callable=AsyncMock, return_value=None),
    ):
        yield


def add_entry(hass, *, discovered=False, host="127.0.0.1", port=59900, options=None):
    data = {"host": host, "port": port}
    unique_id = f"manual:{host}:{port}"
    if discovered:
        data["discovery_name"] = SERVICE
        unique_id = f"service:{SERVICE.lower()}"
    entry = MockConfigEntry(
        domain="infuse", title="TV", unique_id=unique_id, data=data, options=options or {},
    )
    entry.add_to_hass(hass)
    return entry


def player(hass):
    return hass.states.async_all("media_player")[0]


async def discover(hass, port, host="127.0.0.1"):
    result = await hass.config_entries.flow.async_init(
        "infuse", context={"source": "zeroconf"},
        data=SimpleNamespace(host=host, port=port, name=SERVICE),
    )
    await hass.async_block_till_done()
    return result


async def test_single_dropped_request_does_not_flap_player(hass):
    """One lost response must not re-trigger "to: playing" automations."""
    entry = add_entry(hass)
    playing = Playback("playing", 15, 100, MOVIE)
    with patch(API, new_callable=AsyncMock, return_value=playing) as api:
        assert await hass.config_entries.async_setup(entry.entry_id)
        api.side_effect = [aiohttp.ServerDisconnectedError(), playing]
        await hass.data["infuse"][entry.entry_id].async_refresh()
        assert player(hass).state == "playing"


async def test_refused_connection_is_not_retried(hass):
    """A closed port goes straight to Bonjour recovery."""
    entry = add_entry(hass)
    with patch(API, new_callable=AsyncMock, return_value=IDLE) as api:
        assert await hass.config_entries.async_setup(entry.entry_id)
        api.reset_mock()
        api.side_effect = aiohttp.ClientConnectorError(SimpleNamespace(ssl=None, host="h", port=1), OSError(111, "refused"))
        await hass.data["infuse"][entry.entry_id].async_refresh()
        assert api.await_count == 1
        assert player(hass).state == "unavailable"


async def test_late_artwork_does_not_move_playback_position(hass, freezer):
    """A poster arriving seconds later must not rewind the progress bar."""
    release = asyncio.Event()

    async def slow_artwork(*_args):
        await release.wait()
        return "https://image.tmdb.org/t/p/w500/x.jpg"

    entry = add_entry(hass, options={"tmdb_token": "t"})
    with (
        patch(API, new_callable=AsyncMock, return_value=Playback("playing", 100, 1000, MOVIE)),
        patch(BASE + "coordinator.fetch_tmdb_artwork", side_effect=slow_artwork),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        measured = player(hass).attributes["media_position_updated_at"]
        freezer.tick(4)
        release.set()
        await hass.async_block_till_done()
        attributes = player(hass).attributes
        assert attributes["entity_picture"].endswith("/x.jpg")
        assert attributes["media_position"] == 100
        assert attributes["media_position_updated_at"] == measured


async def test_reload_activates_cards_after_legacy_resource_was_removed(hass):
    """docs/migration.md promises that reloading the integration is enough."""
    from homeassistant.setup import async_setup_component

    assert await async_setup_component(hass, "lovelace", {})
    resources = hass.data["lovelace"].resources
    await resources.async_get_info()
    legacy = await resources.async_create_item(
        {"url": "/local/infuse-dashboard-cards.js", "res_type": "module"},
    )
    entry = add_entry(hass)
    with patch(API, new_callable=AsyncMock, return_value=IDLE):
        assert await hass.config_entries.async_setup(entry.entry_id)
        assert [item["id"] for item in resources.async_items()] == [legacy["id"]]
        await resources.async_delete_item(legacy["id"])
        for _ in range(2):  # A second reload must not add a duplicate.
            assert await hass.config_entries.async_reload(entry.entry_id)
        urls = [item["url"] for item in resources.async_items()]
        assert len(urls) == 1
        assert urls[0].startswith("/api/infuse/cards/infuse-dashboard-cards.js?v=")


async def test_recovered_port_is_not_offered_as_a_second_device(hass):
    """The saved port is outdated after recovery; compare the live one too."""
    entry = add_entry(hass)
    with patch(API, new_callable=AsyncMock, return_value=IDLE):
        assert await hass.config_entries.async_setup(entry.entry_id)
        hass.data["infuse"][entry.entry_id].client.update_endpoint("127.0.0.1", 59950)
        result = await discover(hass, 59950)
        assert (result["type"], result["reason"]) == ("abort", "already_configured")

        form = await hass.config_entries.flow.async_init("infuse", context={"source": "user"})
        result = await hass.config_entries.flow.async_configure(
            form["flow_id"], {"host": "127.0.0.1", "port": 59950, "name": "Copy"},
        )
        assert (result["type"], result["reason"]) == ("abort", "already_configured")
