"""Base entity for ADT Control."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MANUFACTURER
from .coordinator import AdtCoordinator


class AdtEntity(CoordinatorEntity[AdtCoordinator]):
    """An entity on the system's one device (panel and zones together)."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: AdtCoordinator, unique_id: str) -> None:
        """Initialize."""
        super().__init__(coordinator)
        system = coordinator.system
        self._attr_unique_id = unique_id
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, system.id)},
            name=system.name,
            manufacturer=MANUFACTURER,
            model="ADT Control",
            serial_number=str(system.unit_id),
            configuration_url="https://control.adt.com/web/system/home",
        )
