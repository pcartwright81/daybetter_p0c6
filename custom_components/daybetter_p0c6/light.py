from __future__ import annotations

from typing import Any, ClassVar

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_EFFECT,
    ATTR_RGB_COLOR,
    ColorMode,
    LightEntity,
    LightEntityFeature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv, entity_platform
from homeassistant.helpers.entity_platform import AddEntitiesCallback
import voluptuous as vol

from . import DayBetterConfigEntry
from .const import ATTR_HEX_DATA, DOMAIN, MAX_RAW_HEX_BYTES, SERVICE_SEND_RAW_COMMAND
from .coordinator import DayBetterDataUpdateCoordinator
from .entity import DayBetterEntity, async_setup_device_entities
from .protocol import validate_raw_hex


def _validate_hex_schema(value: str) -> str:
    try:
        return validate_raw_hex(value, max_bytes=MAX_RAW_HEX_BYTES)
    except ValueError as err:
        raise vol.Invalid(str(err)) from err


async def async_setup_entry(
    hass: HomeAssistant,
    entry: DayBetterConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up DayBetter light entities and register light entity services."""
    platform = entity_platform.async_get_current_platform()
    platform.async_register_entity_service(
        SERVICE_SEND_RAW_COMMAND,
        {vol.Required(ATTR_HEX_DATA): vol.All(cv.string, _validate_hex_schema)},
        "async_send_raw_command",
    )

    async_setup_device_entities(
        entry,
        async_add_entities,
        lambda coordinator, device_id: (DayBetterLightEntity(coordinator, device_id),),
    )


class DayBetterLightEntity(DayBetterEntity, LightEntity):
    """Representation of a DayBetter P0C6 Wi-Fi Tap Lamp."""

    _attr_name = None
    _attr_color_mode = ColorMode.RGB
    _attr_supported_color_modes: ClassVar[set[ColorMode]] = {ColorMode.RGB}

    def __init__(
        self,
        coordinator: DayBetterDataUpdateCoordinator,
        device_id: int,
    ) -> None:
        super().__init__(coordinator, device_id)
        self._attr_unique_id = f"{DOMAIN}_{device_id}"

    @property
    def is_on(self) -> bool | None:
        device = self._device
        return device.is_on if device is not None else None

    @property
    def rgb_color(self) -> tuple[int, int, int] | None:
        device = self._device
        if device is None or device.effect:
            return None
        return device.rgb_color

    @property
    def brightness(self) -> int | None:
        device = self._device
        return device.brightness if device is not None else None

    @property
    def effect(self) -> str | None:
        device = self._device
        return device.effect if device is not None else None

    @property
    def effect_list(self) -> list[str] | None:
        device = self._device
        if device is None:
            return None
        effects = self.coordinator.get_effects_for_pid(device.mold_pid)
        return list(effects) if effects else None

    @property
    def supported_features(self) -> LightEntityFeature:
        device = self._device
        if device is not None and self.coordinator.get_effects_for_pid(device.mold_pid):
            return LightEntityFeature.EFFECT
        return LightEntityFeature(0)

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on the lamp and optionally set RGB color, brightness, or effect."""
        device = self._device
        effect: str | None = kwargs.get(ATTR_EFFECT)
        rgb_color: tuple[int, int, int] | None = kwargs.get(ATTR_RGB_COLOR)
        brightness: int | None = kwargs.get(ATTR_BRIGHTNESS)

        if (
            device is None
            or not device.is_on
            or (effect is None and rgb_color is None and brightness is None)
        ):
            await self.coordinator.async_set_power(self._device_id, True)
            device = self._device

        if effect is not None:
            await self.coordinator.async_set_effect(self._device_id, effect)
            return

        if rgb_color is not None or brightness is not None:
            current_rgb = device.rgb_color if device is not None else None
            target_rgb = (
                rgb_color if rgb_color is not None else (current_rgb or (255, 255, 255))
            )
            await self.coordinator.async_set_rgb(
                self._device_id,
                target_rgb,
                brightness=brightness,
            )

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off the lamp."""
        await self.coordinator.async_set_power(self._device_id, False)

    async def async_send_raw_command(self, hex_data: str) -> None:
        """Send a raw hex command frame to this lamp over WebSocket."""
        await self.coordinator.async_send_raw_command(self._device_id, hex_data)
