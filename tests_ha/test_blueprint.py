"""Run the shipped blueprint in real Home Assistant."""

from datetime import timedelta
from pathlib import Path
import shutil

import pytest
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

SOURCE = Path(__file__).parents[1] / "blueprints/automation/infuse/cinema_lighting.yaml"


@pytest.fixture
def config_dir(hass, tmp_path):
    hass.config.config_dir = str(tmp_path)
    target = tmp_path / "blueprints/automation/infuse/cinema_lighting.yaml"
    target.parent.mkdir(parents=True)
    shutil.copy(SOURCE, target)


async def start(hass, **inputs):
    ran = []
    hass.bus.async_listen("ran", lambda event: ran.append(event.data["what"]))
    hass.states.async_set("media_player.tv", "idle")
    assert await async_setup_component(hass, "automation", {"automation": {"use_blueprint": {
        "path": "infuse/cinema_lighting.yaml",
        "input": {"player": "media_player.tv", **inputs, **{
            f"{name}_actions": [{"event": "ran", "event_data": {"what": name}}]
            for name in ("play", "pause", "stop")
        }},
    }}})
    await hass.async_block_till_done()
    assert hass.states.get("automation.automation_0").state == "on"

    async def to(state, wait=0):
        hass.states.async_set("media_player.tv", state)
        await hass.async_block_till_done()
        if wait:
            async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=wait))
            await hass.async_block_till_done()
    return to, ran


async def test_play_pause_stop(hass, config_dir):
    to, ran = await start(hass)
    await to("playing")
    await to("paused")
    await to("playing")
    await to("idle")
    assert ran == ["play", "pause", "play"]
    await to("idle", wait=16)
    assert ran == ["play", "pause", "play", "stop"]


async def test_suspended_app_counts_as_stop(hass, config_dir):
    to, ran = await start(hass)
    await to("playing")
    await to("unavailable", wait=16)
    assert ran == ["play", "stop"]


async def test_only_after_sunset(hass, config_dir):
    hass.states.async_set("sun.sun", "above_horizon")
    to, ran = await start(hass, only_after_sunset=True)
    await to("playing")
    assert ran == []
    await to("paused")
    hass.states.async_set("sun.sun", "below_horizon")
    await to("playing")
    assert ran == ["play"]


async def test_stop_survives_unavailable_then_idle(hass, config_dir):
    to, ran = await start(hass)
    await to("playing")
    await to("unavailable")
    await to("idle", wait=16)
    assert ran == ["play", "stop"]
