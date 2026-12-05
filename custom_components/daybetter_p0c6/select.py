from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import DayBetterConfigEntry
from .const import DOMAIN
from .coordinator import DayBetterDataUpdateCoordinator
from .entity import DayBetterEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: DayBetterConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up DayBetter effect category and effect select entities."""
    coordinator = entry.runtime_data
    known_ids: set[int] = set()

    @callback
    def _async_add_new_entities() -> None:
        new_ids = sorted(set(coordinator.data or {}) - known_ids)
        if not new_ids:
            return
        known_ids.update(new_ids)
        entities: list[SelectEntity] = []
        for device_id in new_ids:
            entities.append(DayBetterEffectCategorySelect(coordinator, device_id))
            entities.append(DayBetterEffectSelect(coordinator, device_id))
        async_add_entities(entities)

    _async_add_new_entities()
    entry.async_on_unload(coordinator.async_add_listener(_async_add_new_entities))


class _DayBetterEffectSelectBase(DayBetterEntity, SelectEntity):
    """Shared category resolution helpers for DayBetter effect select entities."""

    def _active_category(self) -> str | None:
        device = self._device
        if device is None:
            return None
        catalog = self.coordinator.get_effect_catalog(device.mold_pid)
        if not catalog.by_category:
            return None
        if device.effect_category in catalog.by_category:
            return device.effect_category
        return next(iter(catalog.by_category))


class DayBetterEffectCategorySelect(_DayBetterEffectSelectBase):
    """Select entity to filter effects by category."""

    _attr_translation_key = "effect_category"
    _attr_icon = "mdi:folder-star-outline"

    def __init__(
        self,
        coordinator: DayBetterDataUpdateCoordinator,
        device_id: int,
    ) -> None:
        super().__init__(coordinator, device_id)
        self._attr_unique_id = f"{DOMAIN}_{device_id}_effect_category"

    @property
    def options(self) -> list[str]:
        device = self._device
        if device is None:
            return []
        return self.coordinator.get_effect_catalog(device.mold_pid).categories

    @property
    def current_option(self) -> str | None:
        return self._active_category()

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_set_effect_category(self._device_id, option)


class DayBetterEffectSelect(_DayBetterEffectSelectBase):
    """Select entity showing effects within the chosen category."""

    _attr_translation_key = "effect"
    _attr_icon = "mdi:palette-swatch-outline"

    def __init__(
        self,
        coordinator: DayBetterDataUpdateCoordinator,
        device_id: int,
    ) -> None:
        super().__init__(coordinator, device_id)
        self._attr_unique_id = f"{DOMAIN}_{device_id}_effect"

    @property
    def options(self) -> list[str]:
        device = self._device
        category = self._active_category()
        if device is None or not category:
            return []
        return self.coordinator.get_effect_catalog(device.mold_pid).effects_in_category(
            category
        )

    @property
    def current_option(self) -> str | None:
        device = self._device
        category = self._active_category()
        if device is None or not category or not device.effect:
            return None
        prefix = f"{category}: "
        if device.effect.startswith(prefix):
            scene = device.effect.removeprefix(prefix)
            catalog = self.coordinator.get_effect_catalog(device.mold_pid)
            if scene in catalog.by_category.get(category, {}):
                return scene
        return None

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_set_category_effect(self._device_id, option)
