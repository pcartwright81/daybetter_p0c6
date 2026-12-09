from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING

from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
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
    factory: Callable[[DayBetterDataUpdateCoordinator, int], Iterable[DayBetterEntity]],
) -> None:
    """Register entities for current and dynamically discovered DayBetter devices."""
    coordinator = entry.runtime_data
    known_ids: set[int] = set()
    active_counts: dict[int, int] = {}
    disabled_ids: set[int] = set()

    @callback
    def _async_add_new_entities() -> None:
        new_ids = sorted(set(coordinator.data or {}) - known_ids)
        if not new_ids:
            return
        known_ids.update(new_ids)
        entities: list[DayBetterEntity] = []
        for device_id in new_ids:
            disabled_ids.discard(device_id)
            device_entities = list(factory(coordinator, device_id))
            active_counts[device_id] = len(device_entities)

            def _make_on_remove(did: int) -> Callable[[bool], None]:
                def _on_remove(is_disabled: bool) -> None:
                    if is_disabled:
                        disabled_ids.add(did)
                    remaining = active_counts.get(did, 1) - 1
                    if remaining <= 0:
                        active_counts.pop(did, None)
                        if did not in disabled_ids:
                            known_ids.discard(did)
                    else:
                        active_counts[did] = remaining

                return _on_remove

            on_remove = _make_on_remove(device_id)
            for entity in device_entities:
                entity.set_on_remove(on_remove)
                entities.append(entity)
        async_add_entities(entities)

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
        self._on_remove: Callable[[bool], None] | None = None
        self._attr_device_info = self._build_device_info(
            (coordinator.data or {}).get(device_id)
        )

    def set_on_remove(self, callback_fn: Callable[[bool], None]) -> None:
        """Register a callback invoked when this entity is removed from Home Assistant."""
        self._on_remove = callback_fn

    async def async_will_remove_from_hass(self) -> None:
        """Notify dynamic discovery when this entity is removed from Home Assistant."""
        if self._on_remove is not None:
            registry_entry = getattr(self, "registry_entry", None)
            is_disabled = bool(registry_entry is not None and registry_entry.disabled)
            self._on_remove(is_disabled)
            self._on_remove = None
        await super().async_will_remove_from_hass()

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
