"""Small, useful sensor set; avoid duplicating media player attributes."""

from __future__ import annotations

from datetime import datetime, timedelta

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfTime
from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .coordinator import InfuseCoordinator
from .entity import InfuseEntity


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities) -> None:
    coordinator: InfuseCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([
        *(InfuseSensor(coordinator, entry, key) for key in ("progress", "remaining", "latency")),
        InfuseEndTimeSensor(coordinator, entry),
    ])


class InfuseSensor(InfuseEntity, SensorEntity):
    """Progress, remaining minutes and optional diagnostic latency."""

    def __init__(self, coordinator: InfuseCoordinator, entry: ConfigEntry, key: str) -> None:
        super().__init__(coordinator, entry, key)
        self._key = key
        self._attr_translation_key = key
        if key == "progress":
            self._attr_native_unit_of_measurement = "%"
            self._attr_state_class = SensorStateClass.MEASUREMENT
            self._attr_icon = "mdi:progress-clock"
        elif key == "remaining":
            self._attr_native_unit_of_measurement = UnitOfTime.MINUTES
            self._attr_device_class = SensorDeviceClass.DURATION
            self._attr_icon = "mdi:timer-sand"
        else:
            self._attr_native_unit_of_measurement = "ms"
            self._attr_state_class = SensorStateClass.MEASUREMENT
            self._attr_entity_category = EntityCategory.DIAGNOSTIC
            self._attr_entity_registry_enabled_default = False
            self._attr_icon = "mdi:lan-connect"

    @property
    def native_value(self) -> float | int | None:
        data = self.coordinator.data
        if not data:
            return None
        if self._key == "progress":
            # Whole steps: every change is a recorder row.
            return round(data.progress) if data.progress is not None else None
        if self._key == "remaining":
            # Round down so "below: 5" still triggers as soon as 5:00 is passed.
            return int(data.remaining_seconds // 60) if data.remaining_seconds is not None else None
        return data.latency_ms


class InfuseEndTimeSensor(InfuseEntity, SensorEntity):
    """Clock time at which the current title ends; unknown unless playing."""

    _attr_translation_key = "ends_at"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:clock-end"

    def __init__(self, coordinator: InfuseCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "ends_at")
        self._refresh_end_time()

    def _refresh_end_time(self) -> None:
        data = self.coordinator.data
        remaining = data.remaining_seconds if data and data.state == "playing" else None
        if remaining is None:
            self._attr_native_value = None
            return
        measured = self.coordinator.position_measured_at or dt_util.utcnow()
        end: datetime = measured + timedelta(seconds=remaining)
        shown = self._attr_native_value
        # Polling jitter must not rewrite the state; pausing or seeking does.
        if shown is None or abs(end - shown) > timedelta(seconds=15):
            self._attr_native_value = end

    @callback
    def _handle_coordinator_update(self) -> None:
        self._refresh_end_time()
        super()._handle_coordinator_update()
