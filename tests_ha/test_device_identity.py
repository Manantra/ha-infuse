"""Infuse names its Bonjour service after the device type, not the device.

Two iPhones are both "Infuse (iPhone)", and mDNS renames whichever starts
second. Only the host name in the SRV record tells them apart.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
from zeroconf import ServiceStateChange
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.infuse.diagnostics import async_get_config_entry_diagnostics
from custom_components.infuse.discovery import ResolvedService
from custom_components.infuse.model import InfuseItem, Playback

BASE = "custom_components.infuse."
NAME = "Infuse (iPhone)._infuse-np._tcp.local."
NAME_2 = "Infuse (iPhone) (2)._infuse-np._tcp.local."
OWN, OTHER = "phone-a.local", "phone-b.local"
IDLE = Playback("idle", None, None, None)


class Network:
    """Endpoints that currently answer, and what Bonjour resolves."""

    def __init__(self):
        self.online = set()
        self.services = {}

    async def get(self, client):
        if client.endpoint not in self.online:
            raise aiohttp.ClientConnectionError
        return IDLE

    async def resolve(self, _hass, name, _host=None):
        return self.services.get(name)


@pytest.fixture
def network():
    net = Network()
    none = {"new_callable": AsyncMock, "return_value": None}
    with (
        patch(BASE + "api.InfuseClient.get_now_playing", lambda client: net.get(client)),
        patch(BASE + "coordinator.InfuseCoordinator.async_start_bonjour_updates", new_callable=AsyncMock),
        patch(BASE + "coordinator.async_resolve_service", net.resolve),
        patch(BASE + "coordinator.async_resolve_unicast", **none),
        patch(BASE + "coordinator.async_discover_unicast_services", new_callable=AsyncMock, return_value=()),
        patch(BASE + "config_flow.async_resolve_unicast", **none),
        patch(BASE + "config_flow.async_resolve_endpoint", **none),
    ):
        yield net


async def add(hass, network, *, hostname=OWN, online=True, ip="192.0.2.10", port=1):
    data = {"host": ip, "port": port, "discovery_name": NAME}
    if hostname:
        data["service_hostname"] = hostname
    entry = MockConfigEntry(domain="infuse", title="A", unique_id=f"service:{NAME.lower()}", data=data)
    entry.add_to_hass(hass)
    if online:
        network.online.add((ip, port))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry


async def discover(hass, ip, port, hostname, name=NAME):
    result = await hass.config_entries.flow.async_init(
        "infuse", context={"source": "zeroconf"},
        data=SimpleNamespace(host=ip, port=port, name=name, hostname=hostname and f"{hostname}."),
    )
    await hass.async_block_till_done()
    return result


def endpoint(hass, entry):
    return hass.data["infuse"][entry.entry_id].client.endpoint


@pytest.mark.parametrize("online", [True, False])
async def test_second_device_with_same_name_is_added_separately(hass, network, online):
    entry = await add(hass, network, online=online)
    network.online.add(("192.0.2.20", 2))
    form = await discover(hass, "192.0.2.20", 2, OTHER)
    assert form["type"] == "form"
    assert "phone-b" in form["description_placeholders"]["name"]
    result = await hass.config_entries.flow.async_configure(form["flow_id"], {})
    await hass.async_block_till_done()
    assert result["type"] == "create_entry"
    second = result["result"]
    assert second.unique_id != entry.unique_id
    assert entry.data["host"] == "192.0.2.10"
    assert endpoint(hass, entry) == ("192.0.2.10", 1)
    # Each device keeps its own entry when it returns on another port.
    network.online = {("192.0.2.10", 3), ("192.0.2.20", 4)}
    assert (await discover(hass, "192.0.2.20", 4, OTHER))["reason"] == "already_configured"
    assert (await discover(hass, "192.0.2.10", 3, OWN))["reason"] == "already_configured"
    assert endpoint(hass, entry) == ("192.0.2.10", 3)
    assert endpoint(hass, second) == ("192.0.2.20", 4)


async def test_same_device_is_followed_to_new_address_and_service_name(hass, network):
    entry = await add(hass, network)
    network.online = {("192.0.2.77", 5)}
    result = await discover(hass, "192.0.2.77", 5, "PHONE-A.local", NAME_2)
    assert result["reason"] == "already_configured"
    assert endpoint(hass, entry) == ("192.0.2.77", 5)
    assert entry.data["discovery_name"] == NAME_2
    assert len(hass.config_entries.async_entries("infuse")) == 1


async def test_renamed_device_at_same_address_stays_the_same(hass, network):
    entry = await add(hass, network)
    network.online = {("192.0.2.10", 6)}
    assert (await discover(hass, "192.0.2.10", 6, "renamed.local"))["reason"] == "already_configured"
    assert endpoint(hass, entry) == ("192.0.2.10", 6)
    assert entry.data["service_hostname"] == "renamed.local"


async def test_existing_entry_learns_its_host_name(hass, network):
    entry = await add(hass, network, hostname=None)
    coordinator = hass.data["infuse"][entry.entry_id]
    assert (await discover(hass, "192.0.2.10", 1, OWN))["reason"] == "already_configured"
    assert entry.data["service_hostname"] == OWN
    assert hass.data["infuse"][entry.entry_id] is coordinator  # No reload.


async def test_existing_entry_learns_from_bonjour_event(hass, network):
    entry = await add(hass, network, hostname=None)
    coordinator = hass.data["infuse"][entry.entry_id]
    network.services[NAME] = ResolvedService(("192.0.2.10", 1), OWN)
    coordinator._bonjour_pending.add(NAME)
    await coordinator._async_apply_bonjour_update()
    await hass.async_block_till_done()
    assert entry.data["service_hostname"] == OWN
    assert hass.data["infuse"][entry.entry_id] is coordinator


@pytest.mark.parametrize("path", ["discovery", "event", "recovery"])
@pytest.mark.parametrize("online", [True, False])
async def test_upgraded_entry_is_not_claimed_by_namesake(hass, network, online, path):
    """Right after the upgrade the host name is unknown and phones often sleep."""
    entry = await add(hass, network, hostname=None, online=online)
    coordinator = hass.data["infuse"][entry.entry_id]
    network.online.add(("192.0.2.20", 2))
    network.services[NAME] = ResolvedService(("192.0.2.20", 2), OTHER)
    if path == "discovery":
        assert (await discover(hass, "192.0.2.20", 2, OTHER))["type"] == "form"
    elif path == "event":
        coordinator._on_bonjour_change(None, None, NAME, ServiceStateChange.Added)
        await hass.async_block_till_done(wait_background_tasks=True)
    coordinator._last_rediscovery = float("-inf")
    await coordinator.async_refresh()
    assert endpoint(hass, entry) == ("192.0.2.10", 1)
    assert "service_hostname" not in entry.data
    # Its own device is recognized by the stored address, on any port.
    network.online.add(("192.0.2.10", 7))
    assert (await discover(hass, "192.0.2.10", 7, OWN))["reason"] == "already_configured"
    assert endpoint(hass, entry) == ("192.0.2.10", 7)
    assert entry.data["service_hostname"] == OWN


async def test_diagnostics_do_not_reveal_the_host_name(hass, network):
    network.online.add(("192.0.2.20", 2))
    form = await discover(hass, "192.0.2.20", 2, "iPhone-von-Anna.local")
    entry = (await hass.config_entries.flow.async_configure(form["flow_id"], {}))["result"]
    await hass.async_block_till_done()
    result = await async_get_config_entry_diagnostics(hass, entry)
    assert "anna" not in str(result).casefold()


@pytest.mark.parametrize("path", ["event", "recovery"])
async def test_running_entry_ignores_namesake(hass, network, path):
    entry = await add(hass, network)
    coordinator = hass.data["infuse"][entry.entry_id]
    network.online = {("192.0.2.20", 2)}
    network.services[NAME] = ResolvedService(("192.0.2.20", 2), OTHER)
    if path == "event":
        coordinator._bonjour_pending.add(NAME)
        await coordinator._async_apply_bonjour_update()
    coordinator._last_rediscovery = float("-inf")
    await coordinator.async_refresh()
    assert endpoint(hass, entry) == ("192.0.2.10", 1)
    assert coordinator.last_update_success is False


async def test_running_entry_follows_own_host_under_new_service_name(hass, network):
    entry = await add(hass, network)
    coordinator = hass.data["infuse"][entry.entry_id]
    network.online = {("192.0.2.77", 5)}
    network.services[NAME_2] = ResolvedService(("192.0.2.77", 5), OWN)
    coordinator._bonjour_pending.add(NAME_2)
    await coordinator._async_apply_bonjour_update()
    await hass.async_block_till_done()
    assert endpoint(hass, entry) == ("192.0.2.77", 5)
    assert entry.data["discovery_name"] == NAME_2


async def test_reconfigure_to_other_host_forgets_host_name(hass, network):
    entry = await add(hass, network)
    network.online.add(("192.0.2.50", 9))
    form = await hass.config_entries.flow.async_init(
        "infuse", context={"source": "reconfigure", "entry_id": entry.entry_id},
    )
    await hass.config_entries.flow.async_configure(form["flow_id"], {"host": "192.0.2.50", "port": 9})
    await hass.async_block_till_done()
    assert "service_hostname" not in entry.data
    assert endpoint(hass, entry) == ("192.0.2.50", 9)


@pytest.mark.parametrize("path", ["event", "recovery"])
async def test_address_reused_by_another_configured_device(hass, network, path):
    """The router may hand a sleeping phone's address to the other phone."""
    entry = await add(hass, network)
    other = MockConfigEntry(domain="infuse", title="B", unique_id="b", data={
        "host": "192.0.2.20", "port": 2, "discovery_name": NAME, "service_hostname": OTHER,
    })
    other.add_to_hass(hass)
    coordinator = hass.data["infuse"][entry.entry_id]
    network.online = {("192.0.2.10", 8)}
    network.services[NAME] = ResolvedService(("192.0.2.10", 8), OTHER)
    if path == "event":
        coordinator._bonjour_pending.add(NAME)
        await coordinator._async_apply_bonjour_update()
    coordinator._last_rediscovery = float("-inf")
    with patch(BASE + "coordinator.async_resolve_unicast", new_callable=AsyncMock,
               return_value=("192.0.2.10", 8)):
        await coordinator.async_refresh()
    assert endpoint(hass, entry) == ("192.0.2.10", 1)
    assert entry.data["service_hostname"] == OWN
    # The phone is found again as soon as it announces its new address.
    network.online.add(("192.0.2.11", 9))
    assert (await discover(hass, "192.0.2.11", 9, OWN))["reason"] == "already_configured"
    assert endpoint(hass, entry) == ("192.0.2.11", 9)


@pytest.mark.parametrize(("service", "hostname", "title"), [
    ("Infuse (iPhone)", "iPhone-von-Anna.local", "Infuse (iPhone) – iPhone-von-Anna"),
    # The number only reflects who started second and may move to another device.
    ("Infuse (iPhone) (2)", "iPhone-von-Ben.local", "Infuse (iPhone) – iPhone-von-Ben"),
    # Macs already carry their host name.
    ("Infuse (macbook-pro)", "MacBook-Pro.local", "Infuse (macbook-pro)"),
    ("Infuse (iPhone)", None, "Infuse (iPhone)"),
])
async def test_every_discovered_device_is_named_after_its_host(hass, network, service, hostname, title):
    network.online.add(("192.0.2.20", 2))
    form = await discover(hass, "192.0.2.20", 2, hostname, f"{service}._infuse-np._tcp.local.")
    assert form["description_placeholders"]["name"] == title
    result = await hass.config_entries.flow.async_configure(form["flow_id"], {})
    await hass.async_block_till_done()
    assert result["title"] == title


async def test_phones_that_swap_service_names_keep_their_entries(hass, network):
    """Seen on real devices: whichever phone starts second becomes "(2)"."""
    first = await add(hass, network)
    network.online.add(("192.0.2.20", 2))
    form = await discover(hass, "192.0.2.20", 2, OTHER, NAME_2)
    second = (await hass.config_entries.flow.async_configure(form["flow_id"], {}))["result"]
    await hass.async_block_till_done()
    network.online = {("192.0.2.10", 3), ("192.0.2.20", 4)}
    await discover(hass, "192.0.2.20", 4, OTHER, NAME)
    await discover(hass, "192.0.2.10", 3, OWN, NAME_2)
    assert endpoint(hass, first) == ("192.0.2.10", 3)
    assert endpoint(hass, second) == ("192.0.2.20", 4)
    assert len(hass.config_entries.async_entries("infuse")) == 2


@pytest.mark.parametrize("ip", ["192.0.2.10", "192.0.2.77"])
async def test_recovery_finds_own_host_after_name_swap(hass, network, ip):
    """The announcement may arrive before the API answers, or get lost."""
    entry = await add(hass, network)
    coordinator = hass.data["infuse"][entry.entry_id]
    network.online = {("192.0.2.20", 4)}
    network.services = {
        NAME: ResolvedService(("192.0.2.20", 4), OTHER),
        NAME_2: ResolvedService((ip, 3), OWN),
    }
    for name in (NAME, NAME_2):
        coordinator._on_bonjour_change(None, None, name, ServiceStateChange.Added)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert endpoint(hass, entry) == ("192.0.2.10", 1)  # Not answering yet.
    network.online.add((ip, 3))
    coordinator._last_rediscovery = float("-inf")
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert coordinator.last_update_success
    assert endpoint(hass, entry) == (ip, 3)
    assert entry.data["discovery_name"] == NAME_2


async def test_recovery_forgets_removed_services(hass, network):
    entry = await add(hass, network)
    coordinator = hass.data["infuse"][entry.entry_id]
    coordinator._on_bonjour_change(None, None, NAME_2, ServiceStateChange.Added)
    coordinator._on_bonjour_change(None, None, NAME_2, ServiceStateChange.Removed)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert coordinator._announced_services == set()
