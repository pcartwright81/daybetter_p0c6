from __future__ import annotations

from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import DayBetterDevice
from .const import DOMAIN
from .coordinator import DayBetterDataUpdateCoordinator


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
    def device_info(self) -> DeviceInfo:
        return self._attr_device_info

    @property
    def available(self) -> bool:
        device = self._device
        return super().available and device is not None and device.online
