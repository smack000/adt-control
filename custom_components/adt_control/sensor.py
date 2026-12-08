"""Zone battery levels."""

from __future__ import annotations

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import Sensor
from .coordinator import AdtConfigEntry, AdtCoordinator
from .entity import AdtEntity

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AdtConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add a battery sensor for every zone that reports a battery level."""
    coordinator = entry.runtime_data.coordinator
    async_add_entities(
        AdtBattery(coordinator, sensor)
        for sensor in coordinator.data.sensors.values()
        if sensor.battery is not None
    )


class AdtBattery(AdtEntity, SensorEntity):
    """Battery level of one zone (0-100; ADT reports it in steps, e.g. 40, 60, 80, 100)."""

    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: AdtCoordinator, sensor: Sensor) -> None:
        """Initialize."""
        super().__init__(coordinator, f"{sensor.id}_battery")
        self.sensor_id = sensor.id
        self._attr_name = f"{sensor.name} battery"

    @property
    def native_value(self) -> int | None:
        """Battery percent."""
        s = self.coordinator.data.sensors.get(self.sensor_id)
        return s.battery if s else None
