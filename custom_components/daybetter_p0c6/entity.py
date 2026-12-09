from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING

from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import DayBetterDevice
from .const import DOMAIN
from .coordinator import DayBetterDataUpdateCoordinator

if TYPE_CHECKING:
    from . import DayBetterConfigEntry


def async_setup_device_entities(
    entry: DayBetterConfigEntry,
    async_add_entities: AddEntitiesCallback,
    factory: Callable[[DayBetterDataUpdateCoordinator, int], Iterable[Entity]],
) -> None:
    """Register entities for current and dynamically discovered DayBetter devices."""
    coordinator = entry.runtime_data
    known_ids: set[int] = set()

    @callback
    def _async_add_new_entities() -> None:
        new_ids = sorted(set(coordinator.data or {}) - known_ids)
        if not new_ids:
            return
        known_ids.update(new_ids)
        async_add_entities(
            entity
            for device_id in new_ids
            for entity in factory(coordinator, device_id)
        )

    _async_add_new_entities()
    entry.async_on_unload(coordinator.async_add_listener(_async_add_new_entities))


class DayBetterEntity(CoordinatorEntity[DayBetterDataUpdateCoordinator]):
    """Base entity for DayBetter P0C6 devices."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: DayBetterDataUpdateCoordinator,
        device_id: int,
    ) -> None:
        super().__init__(coordinator)
        self._device_id = device_id
        self._attr_device_info = self._build_device_info(
            (coordinator.data or {}).get(device_id)
        )

    def _build_device_info(self, device: DayBetterDevice | None) -> DeviceInfo:
        connections: set[tuple[str, str]] = set()
        if device is not None:
            if device.wlan_mac:
                connections.add((dr.CONNECTION_NETWORK_MAC, device.wlan_mac))
            if device.mac:
                connections.add((dr.CONNECTION_BLUETOOTH, device.mac))
            return DeviceInfo(
                identifiers={(DOMAIN, str(device.device_id))},
                connections=connections,
                name=device.name,
                manufacturer="DayBetter",
                model=device.mold_pid,
            )
        return DeviceInfo(
            identifiers={(DOMAIN, str(self._device_id))},
            manufacturer="DayBetter",
        )

    @property
    def _device(self) -> DayBetterDevice | None:
        return (self.coordinator.data or {}).get(self._device_id)

    @property
    def available(self) -> bool:
        device = self._device
        return super().available and device is not None and device.online
