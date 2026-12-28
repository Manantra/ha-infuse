"""Regressions reproduced against real Home Assistant Core with a mocked Infuse API."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
from homeassistant.const import EVENT_STATE_CHANGED
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.infuse.discovery import ResolvedService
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
        patch(BASE + "coordinator.async_resolve_service", new_callable=AsyncMock, return_value=None),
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


async def discover(hass, port, host="127.0.0.1", hostname=None):
    result = await hass.config_entries.flow.async_init(
        "infuse", context={"source": "zeroconf"},
        data=SimpleNamespace(host=host, port=port, name=SERVICE, hostname=hostname),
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


async def test_port_change_does_not_reload_or_lose_start_event(hass):
    """tvOS gives Infuse a new port on resume; entities must stay available."""
    entry = add_entry(hass, discovered=True)
    started, states = [], []
    hass.bus.async_listen("infuse_playback_started", started.append)
    with patch(API, new_callable=AsyncMock, return_value=IDLE) as api:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = hass.data["infuse"][entry.entry_id]
        hass.bus.async_listen(
            EVENT_STATE_CHANGED, lambda event: states.append(event.data["new_state"].state),
        )
        api.return_value = Playback("playing", 1, 100, MOVIE)
        await discover(hass, 59901)
        assert entry.data["port"] == 59901
        assert hass.data["infuse"][entry.entry_id] is coordinator
        assert coordinator.client.endpoint == ("127.0.0.1", 59901)
        assert len(started) == 1
        assert "unavailable" not in states


async def test_stale_announcement_keeps_working_endpoint(hass):
    entry = add_entry(hass, discovered=True)

    async def only_current_port(client):
        if client.endpoint[1] != 59900:
            raise aiohttp.ClientConnectionError
        return IDLE

    with patch(API, only_current_port):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await discover(hass, 59901)
        assert hass.data["infuse"][entry.entry_id].client.endpoint == ("127.0.0.1", 59900)
        assert player(hass).state == "idle"


async def test_offline_device_follows_new_address_from_entry(hass):
    entry = add_entry(hass, discovered=True)
    hass.config_entries.async_update_entry(entry, data={**entry.data, "service_hostname": "tv.local"})
    with patch(API, new_callable=AsyncMock, side_effect=aiohttp.ClientConnectionError):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await discover(hass, 59901, host="127.0.0.2", hostname="tv.local.")
        assert hass.data["infuse"][entry.entry_id].client.endpoint == ("127.0.0.2", 59901)


async def test_option_and_title_changes_still_reload(hass):
    entry = add_entry(hass)
    with patch(API, new_callable=AsyncMock, return_value=IDLE):
        assert await hass.config_entries.async_setup(entry.entry_id)
        first = hass.data["infuse"][entry.entry_id]
        hass.config_entries.async_update_entry(entry, options={"poll_interval": 30})
        await hass.async_block_till_done()
        second = hass.data["infuse"][entry.entry_id]
        assert second is not first
        assert second.update_interval.total_seconds() == 30
        hass.config_entries.async_update_entry(entry, title="Renamed")
        await hass.async_block_till_done()
        assert hass.data["infuse"][entry.entry_id] is not second


async def test_offline_device_does_not_delay_startup_with_recovery(hass):
    """Recovery can take ~15 s per sleeping device; run it after setup."""
    entry = add_entry(hass, discovered=True)
    release = asyncio.Event()

    async def slow_lookup(*_args, **_kwargs):
        await release.wait()
        return ResolvedService(("127.0.0.1", 59901), None)

    async def only_new_port(client):
        if client.endpoint[1] != 59901:
            raise aiohttp.ClientConnectionError
        return IDLE

    with (
        patch(API, only_new_port),
        patch(BASE + "coordinator.async_resolve_service", side_effect=slow_lookup) as lookup,
    ):
        assert await asyncio.wait_for(hass.config_entries.async_setup(entry.entry_id), 2)
        assert player(hass).state == "unavailable"
        release.set()
        await hass.async_block_till_done(wait_background_tasks=True)
        assert player(hass).state == "idle"
        assert lookup.await_count == 1


async def test_unloading_during_background_recovery_is_clean(hass):
    entry = add_entry(hass, discovered=True)
    waiting = asyncio.Event()

    async def hang(*_args, **_kwargs):
        waiting.set()
        await asyncio.Event().wait()

    with (
        patch(API, new_callable=AsyncMock, side_effect=aiohttp.ClientConnectionError),
        patch(BASE + "coordinator.async_resolve_service", side_effect=hang),
    ):
        assert await asyncio.wait_for(hass.config_entries.async_setup(entry.entry_id), 2)
        await asyncio.wait_for(waiting.wait(), 2)
        assert await hass.config_entries.async_unload(entry.entry_id)
        assert entry.entry_id not in hass.data["infuse"]


async def test_unexpected_setup_error_is_logged(hass, caplog):
    """The dialog says "Check logs", so there must be something to find."""
    from custom_components.infuse.config_flow import InfuseConfigFlow

    flow = InfuseConfigFlow()
    flow.hass = hass
    with patch(API, new_callable=AsyncMock, side_effect=KeyError("boom")):
        assert await flow._test_connection("127.0.0.1", 1) == "unknown"
    assert "KeyError" in caplog.text


async def test_diagnostics_of_disabled_entry(hass):
    from custom_components.infuse.diagnostics import async_get_config_entry_diagnostics

    result = await async_get_config_entry_diagnostics(hass, add_entry(hass))
    assert result["connected"] is False
    assert "127.0.0.1" not in str(result)


async def test_hostname_entry_recovers_and_keeps_its_hostname(hass):
    """Bonjour answers with IPs, but the form also accepts a host name."""
    entry = add_entry(hass, host="appletv.lan")

    async def only_new_port(client):
        if client.endpoint != ("appletv.lan", 59901):
            raise aiohttp.ClientConnectionError
        return IDLE

    with (
        patch(API, only_new_port),
        patch(BASE + "coordinator.async_resolve_host_ip", new_callable=AsyncMock, return_value="192.0.2.5"),
        patch(BASE + "coordinator.async_discover_unicast_services", new_callable=AsyncMock,
              return_value=(SERVICE,)) as names,
        patch(BASE + "coordinator.async_resolve_unicast", new_callable=AsyncMock,
              return_value=("192.0.2.5", 59901)),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        names.assert_awaited_once_with("192.0.2.5")
        assert hass.data["infuse"][entry.entry_id].client.endpoint == ("appletv.lan", 59901)
        assert player(hass).state == "idle"


async def test_recorder_volume_during_playback(hass, freezer):
    """Tenths of a percent or minute would write a row on nearly every poll."""
    entry = add_entry(hass)
    changes = {}

    def count(event):
        entity_id = event.data["entity_id"]
        changes[entity_id] = changes.get(entity_id, 0) + 1

    with patch(API, new_callable=AsyncMock, return_value=Playback("playing", 0, 7200, MOVIE)) as api:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        hass.bus.async_listen(EVENT_STATE_CHANGED, count)
        for poll in range(1, 721):  # One hour at the default interval.
            freezer.tick(5)
            api.return_value = Playback("playing", poll * 5.0, 7200, MOVIE)
            await hass.data["infuse"][entry.entry_id].async_refresh()
        await hass.async_block_till_done()
    assert hass.states.get("sensor.tv_progress").state == "50"
    assert hass.states.get("sensor.tv_time_remaining").state == "60"
    assert changes == {"sensor.tv_progress": 50, "sensor.tv_time_remaining": 60}


def test_every_flow_result_has_a_translation():
    """Custom integrations do not inherit Home Assistant's common strings."""
    import json
    from pathlib import Path

    root = Path(__file__).parents[1] / "custom_components/infuse"
    files = [json.loads((root / name).read_text())
             for name in ("strings.json", "translations/en.json", "translations/de.json")]

    def keys(node, prefix=""):
        if not isinstance(node, dict):
            return {prefix}
        return set().union(*(keys(value, f"{prefix}.{key}") for key, value in node.items()))

    assert keys(files[0]) == keys(files[1]) == keys(files[2])
    for data in files:
        assert {"reconfigure_successful", "unique_id_mismatch", "already_in_progress"} <= set(data["config"]["abort"])


@pytest.mark.parametrize(("status", "expected"), [(401, "form"), (200, "create_entry"), (None, "create_entry")])
async def test_options_reject_only_a_token_tmdb_refuses(hass, aioclient_mock, status, expected):
    """A typo is reported; an unreachable TMDB never blocks saving."""
    url = "https://api.themoviedb.org/3/authentication"
    aioclient_mock.get(url, **({"status": status} if status else {"exc": TimeoutError()}))
    entry = add_entry(hass)
    form = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        form["flow_id"], {"poll_interval": 7, "language": "en-US", "tmdb_token": "Bearer abc.def"},
    )
    assert result["type"] == expected
    assert aioclient_mock.mock_calls[0][3]["Authorization"] == "Bearer abc.def"
    if expected == "form":
        assert result["errors"] == {"tmdb_token": "invalid_tmdb_token"}
        assert result["data_schema"]({"language": "en-US"})["poll_interval"] == 7
    else:
        assert entry.options["tmdb_token"] == "abc.def"


async def test_setup_reports_refused_token(hass, aioclient_mock):
    aioclient_mock.get("https://api.themoviedb.org/3/authentication", status=401)
    with patch(API, new_callable=AsyncMock, return_value=IDLE):
        form = await hass.config_entries.flow.async_init("infuse", context={"source": "user"})
        result = await hass.config_entries.flow.async_configure(
            form["flow_id"], {"host": "127.0.0.1", "port": 5, "name": "TV", "tmdb_token": "bad"},
        )
        assert result["errors"] == {"tmdb_token": "invalid_tmdb_token"}
        form = await discover(hass, 59900)
        result = await hass.config_entries.flow.async_configure(form["flow_id"], {"tmdb_token": "bad"})
        assert result["errors"] == {"tmdb_token": "invalid_tmdb_token"}


@pytest.mark.parametrize(("configured", "expected"), [
    ("de", "de-DE"), ("en", "en-US"), ("en-GB", "en-US"), ("fr", "fr-FR"), ("xx", "en-US"),
])
async def test_poster_language_defaults_to_home_assistant(hass, configured, expected):
    hass.config.language = configured
    entry = add_entry(hass, options={"tmdb_token": "t"})
    with (
        patch(API, new_callable=AsyncMock, return_value=Playback("playing", 1, 10, MOVIE)),
        patch(BASE + "coordinator.fetch_tmdb_artwork", new_callable=AsyncMock, return_value=None) as tmdb,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert tmdb.await_args.args[3] == expected


@pytest.mark.parametrize(("position", "following", "gap", "expected"), [
    (95, IDLE, 5, 1),
    (50, IDLE, 5, 0),
    (95, Playback("playing", 0, 100, InfuseItem(kind="movie", tmdb_id="2", title="Next")), 5, 1),
    (95, Playback("paused", 96, 100, MOVIE), 5, 0),
    (95, IDLE, 3600, 0),  # Infuse was suspended; do not fire an hour later.
])
async def test_finished_event(hass, freezer, position, following, gap, expected):
    entry = add_entry(hass)
    finished, idle = [], []
    hass.bus.async_listen("infuse_playback_finished", finished.append)
    hass.bus.async_listen("infuse_playback_idle", idle.append)
    with patch(API, new_callable=AsyncMock, return_value=Playback("playing", position, 100, MOVIE)) as api:
        assert await hass.config_entries.async_setup(entry.entry_id)
        freezer.tick(gap)
        api.return_value = following
        await hass.data["infuse"][entry.entry_id].async_refresh()
        await hass.async_block_till_done()
    assert len(finished) == expected
    if finished:
        assert finished[0].data["title"] == "Demo"
        assert finished[0].data["tmdb_id"] == "1"
    if idle:
        assert idle[0].data["title"] is None
        assert idle[0].data["previous_title"] == "Demo"


async def test_end_time_sensor_is_stable_while_playing(hass, freezer):
    from datetime import timedelta

    from homeassistant.util import dt as dt_util

    entry = add_entry(hass)
    seen = set()
    start = dt_util.utcnow()
    with patch(API, new_callable=AsyncMock, return_value=Playback("playing", 0, 3600, MOVIE)) as api:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = hass.data["infuse"][entry.entry_id]
        for poll in range(60):  # Infuse reports whole seconds, polls jitter.
            freezer.tick(5)
            api.return_value = Playback("playing", poll * 5 + 5 + poll % 3, 3600, MOVIE)
            await coordinator.async_refresh()
            seen.add(hass.states.get("sensor.tv_ends_at").state)
        assert len(seen) == 1
        end = dt_util.parse_datetime(seen.pop())
        assert abs(end - start - timedelta(hours=1)) < timedelta(seconds=5)
        api.return_value = Playback("playing", 1800, 3600, MOVIE)  # Seek.
        await coordinator.async_refresh()
        moved = dt_util.parse_datetime(hass.states.get("sensor.tv_ends_at").state)
        assert end - moved > timedelta(minutes=20)
        api.return_value = Playback("paused", 1800, 3600, MOVIE)
        await coordinator.async_refresh()
        assert hass.states.get("sensor.tv_ends_at").state == "unknown"


@pytest.mark.parametrize("discovered", [False, True])
async def test_device_claimed_during_token_check_is_not_added_twice(hass, discovered):
    """Another entry may recover onto the endpoint while TMDB is still answering."""
    entry = add_entry(hass)

    async def recover_meanwhile(*_args):
        hass.data["infuse"][entry.entry_id].client.update_endpoint("127.0.0.1", 59950)
        return False

    with (
        patch(API, new_callable=AsyncMock, return_value=IDLE),
        patch(BASE + "config_flow.tmdb_refuses_token", side_effect=recover_meanwhile),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        if discovered:
            form, data = await discover(hass, 59950), {"tmdb_token": "t"}
        else:
            form = await hass.config_entries.flow.async_init("infuse", context={"source": "user"})
            data = {"host": "127.0.0.1", "port": 59950, "name": "Copy", "tmdb_token": "t"}
        result = await hass.config_entries.flow.async_configure(form["flow_id"], data)
        assert (result["type"], result["reason"]) == ("abort", "already_configured")


async def test_hostname_and_address_of_one_device_are_duplicates(hass):
    entry = add_entry(hass, host="appletv.lan")

    async def resolve(host):
        return "192.0.2.5" if host == "appletv.lan" else host

    with (
        patch(API, new_callable=AsyncMock, return_value=IDLE),
        patch(BASE + "coordinator.async_resolve_host_ip", side_effect=resolve),
        patch(BASE + "config_flow.async_resolve_host_ip", side_effect=resolve, create=True),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        result = await discover(hass, 59900, host="192.0.2.5")
        assert (result["type"], result.get("reason")) == ("abort", "already_configured")
        # Another device, or another port on this one, can still be added.
        assert (await discover(hass, 59900, host="192.0.2.6"))["type"] == "form"


@pytest.mark.parametrize("newer", ["entry", "recovery"])
async def test_slow_probe_does_not_replace_newer_endpoint(hass, newer):
    entry = add_entry(hass, discovered=True)
    probing, release = asyncio.Event(), asyncio.Event()

    async def api(client):
        if client.endpoint[1] == 59901:
            probing.set()
            await release.wait()
        return IDLE

    with patch(API, api):
        assert await hass.config_entries.async_setup(entry.entry_id)
        coordinator = hass.data["infuse"][entry.entry_id]
        hass.config_entries.async_update_entry(entry, data={**entry.data, "port": 59901})
        await asyncio.wait_for(probing.wait(), 2)
        if newer == "entry":  # Back to the port that is still in use.
            hass.config_entries.async_update_entry(entry, data={**entry.data, "port": 59900})
            expected = 59900
        else:
            coordinator._update_endpoint(("127.0.0.1", 59902))
            expected = 59902
        release.set()
        await hass.async_block_till_done()
        assert coordinator.client.endpoint == ("127.0.0.1", expected)


async def test_recovery_uses_endpoint_found_meanwhile(hass):
    """Recovery must neither undo a newer endpoint nor report it as offline."""
    entry = add_entry(hass, discovered=True)
    online = {59900}

    async def api(client):
        if client.endpoint[1] == 59901:  # A stale but answering candidate.
            hass.data["infuse"][entry.entry_id]._update_endpoint(("127.0.0.1", 59902))
            online.add(59902)
            return IDLE
        if client.endpoint[1] not in online:
            raise aiohttp.ClientConnectionError
        return IDLE

    with (
        patch(API, api),
        patch(BASE + "coordinator.async_resolve_service", new_callable=AsyncMock,
              return_value=ResolvedService(("127.0.0.1", 59901), None)),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        coordinator = hass.data["infuse"][entry.entry_id]
        online.clear()
        await coordinator.async_refresh()
        assert coordinator.client.endpoint == ("127.0.0.1", 59902)
        assert player(hass).state == "idle"
