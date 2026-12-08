"""The alarm panel."""

from __future__ import annotations

from homeassistant.components.alarm_control_panel import (
    AlarmControlPanelEntity,
    AlarmControlPanelEntityFeature,
    AlarmControlPanelState,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import KNOWN_PARTITION_STATES, Partition, PartitionState
from .coordinator import AdtConfigEntry, AdtCoordinator
from .entity import AdtEntity

PARALLEL_UPDATES = 1

STATE_MAP = {
    PartitionState.DISARMED: AlarmControlPanelState.DISARMED,
    PartitionState.ARMED_STAY: AlarmControlPanelState.ARMED_HOME,
    PartitionState.ARMED_AWAY: AlarmControlPanelState.ARMED_AWAY,
    PartitionState.ARMED_NIGHT: AlarmControlPanelState.ARMED_NIGHT,
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AdtConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add one panel entity per partition."""
    coordinator = entry.runtime_data.coordinator
    async_add_entities(
        AdtAlarmPanel(coordinator, pid) for pid in coordinator.system.partition_ids
    )


class AdtAlarmPanel(AdtEntity, AlarmControlPanelEntity):
    """An ADT Control partition."""

    _attr_name = None
    # Changes with every poll; recording it would add a row a minute.
    _unrecorded_attributes = frozenset({"confirmed_at"})
    # No code to arm or disarm (Jack, 2026-12-07): ADT Control's API needs none, and
    # HA's own login is the guard. Anyone who can use this entity disarms the panel.
    _attr_code_arm_required = False
    _attr_supported_features = (
        AlarmControlPanelEntityFeature.ARM_HOME
        | AlarmControlPanelEntityFeature.ARM_AWAY
    )

    def __init__(self, coordinator: AdtCoordinator, partition_id: str) -> None:
        """Initialize."""
        super().__init__(coordinator, partition_id)
        self.partition_id = partition_id

    @property
    def partition(self) -> Partition | None:
        """The partition's latest state."""
        return self.coordinator.data.partitions.get(self.partition_id)

    @property
    def available(self) -> bool:
        """Available whenever the partition is known, even if the last poll failed.

        HA silently skips unavailable entities in service calls, so an "arm when we
        leave" automation would do nothing and report nothing. Kept available, the
        command runs and either succeeds or raises. The state shows unknown instead.
        """
        return self.coordinator.data is not None and self.partition is not None

    @property
    def alarm_state(self) -> AlarmControlPanelState | None:
        """Map the partition state; an active alarm wins over everything."""
        p = self.partition
        if p is None or not self.coordinator.last_update_success:
            return None
        if p.has_active_alarm:
            return AlarmControlPanelState.TRIGGERED
        if p.state not in KNOWN_PARTITION_STATES:
            return None
        # A command sent from HA and not answered yet wins over the last read.
        target = self.coordinator.in_flight_target(self.partition_id)
        if target is None and p.desired_state in KNOWN_PARTITION_STATES:
            target = PartitionState(p.desired_state)
        if target is not None and target != p.state:
            if target == PartitionState.DISARMED:
                return AlarmControlPanelState.DISARMING
            return AlarmControlPanelState.ARMING
        return STATE_MAP.get(PartitionState(p.state))

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        """Raw fields worth seeing when something looks wrong."""
        p = self.partition
        if p is None:
            return {}
        if not self.coordinator.last_update_success:
            # The rest would be the last good read, shown as if current.
            return {"confirmed_at": self.coordinator.data.confirmed_at}
        return {
            "adt_state": p.state,
            "adt_desired_state": p.desired_state,
            "malfunctioning": p.is_malfunctioning,
            "open_bypassable_sensors": bool(p.raw.get("hasOpenBypassableSensors")),
            "sensor_trouble": bool(p.raw.get("hasSensorInTroubleCondition")),
            "confirmed_at": self.coordinator.data.confirmed_at,
        }

    async def async_alarm_disarm(self, code: str | None = None) -> None:
        """Disarm."""
        client = self.coordinator.client
        await self.coordinator.async_command(
            self.partition_id,
            PartitionState.DISARMED,
            lambda: client.disarm(self.partition_id),
        )

    async def async_alarm_arm_away(self, code: str | None = None) -> None:
        """Arm away."""
        client = self.coordinator.client
        await self.coordinator.async_command(
            self.partition_id,
            PartitionState.ARMED_AWAY,
            lambda: client.arm_away(self.partition_id),
        )

    async def async_alarm_arm_home(self, code: str | None = None) -> None:
        """Arm stay."""
        client = self.coordinator.client
        await self.coordinator.async_command(
            self.partition_id,
            PartitionState.ARMED_STAY,
            lambda: client.arm_stay(self.partition_id),
        )
