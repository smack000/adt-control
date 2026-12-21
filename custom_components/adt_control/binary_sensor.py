"""Zones as binary sensors."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import Sensor, SensorState, SensorType
from .const import LOGGER
from .coordinator import AdtConfigEntry, AdtCoordinator
from .entity import AdtEntity

PARALLEL_UPDATES = 0

# Fobs, keypads and the image sensor have no open/active state worth showing.
SKIPPED_TYPES = {SensorType.PANIC, SensorType.KEYPAD, SensorType.IMAGE_SENSOR}

# CLOSED (1), OPEN (2, 2026-12-21) and IDLE (3) have been seen live; ACTIVE (4) and the
# water states are Alarm.com's enum. Both sides are listed explicitly: any other value shows
# as unknown, never as "closed / clear". TODO: confirm ACTIVE with a motion zone.
ON_STATES = {SensorState.OPEN, SensorState.ACTIVE, SensorState.WET}
OFF_STATES = {SensorState.CLOSED, SensorState.IDLE, SensorState.DRY}


def device_class_for(sensor: Sensor) -> BinarySensorDeviceClass | None:
    """Device class from deviceType; smoke and heat share type 5, so the name decides."""
    name = sensor.name.lower()
    match sensor.device_type:
        case SensorType.CONTACT:
            return (
                BinarySensorDeviceClass.DOOR
                if "door" in name
                else BinarySensorDeviceClass.OPENING
            )
        case SensorType.MOTION:
            return BinarySensorDeviceClass.MOTION
        case SensorType.SMOKE_HEAT:
            return (
                BinarySensorDeviceClass.HEAT
                if "heat" in name
                else BinarySensorDeviceClass.SMOKE
            )
        case SensorType.CO:
            return BinarySensorDeviceClass.CO
        case SensorType.GLASS_BREAK:
            return BinarySensorDeviceClass.SAFETY
    return None


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AdtConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add a binary sensor per zone."""
    coordinator = entry.runtime_data.coordinator
    entities: list[BinarySensorEntity] = [
        AdtZone(coordinator, sensor)
        for sensor in coordinator.data.sensors.values()
        if sensor.device_type not in SKIPPED_TYPES
    ]
    entities.append(AdtPushConnected(coordinator))
    async_add_entities(entities)


class AdtZone(AdtEntity, BinarySensorEntity):
    """One zone."""

    def __init__(self, coordinator: AdtCoordinator, sensor: Sensor) -> None:
        """Initialize."""
        super().__init__(coordinator, sensor.id)
        self.sensor_id = sensor.id
        self._attr_name = sensor.name
        self._attr_device_class = device_class_for(sensor)
        self._warned_states: set[int] = set()

    @property
    def sensor(self) -> Sensor | None:
        """The zone's latest state."""
        return self.coordinator.data.sensors.get(self.sensor_id)

    @property
    def available(self) -> bool:
        """Unavailable when missing from the poll or reporting a malfunction."""
        s = self.sensor
        return super().available and s is not None and not s.is_malfunctioning

    @property
    def is_on(self) -> bool | None:
        """Open, active or wet."""
        s = self.sensor
        if s is None:
            return None
        if self.coordinator.is_pulsing(self.sensor_id):
            # Opened and shut faster than the panel reported; REST still says closed.
            return True
        # A push that said open/closed wins until a read catches up with it.
        state = self.coordinator.pushed_state(self.sensor_id) or s.state
        if state in ON_STATES:
            return True
        if state in OFF_STATES:
            return False
        if state and state not in self._warned_states:
            self._warned_states.add(state)
            LOGGER.warning(
                "%s reports state %s, which this integration does not know; showing unknown",
                s.name,
                state,
            )
        return None

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        """Bypass and the raw state, for checking the mapping."""
        s = self.sensor
        if s is None:
            return {}
        return {
            "bypassed": s.is_bypassed,
            "adt_state": s.state,
            "adt_device_type": s.device_type,
        }


class AdtPushConnected(AdtEntity, BinarySensorEntity):
    """Whether the websocket push is connected. Off means updates wait for the poll."""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "push"

    def __init__(self, coordinator: AdtCoordinator) -> None:
        """Initialize."""
        super().__init__(coordinator, f"{coordinator.system.id}_push")

    @property
    def available(self) -> bool:
        """Always available: it reports on the connection itself."""
        return True

    @property
    def is_on(self) -> bool:
        """Push connected."""
        return self.coordinator.push.connected
