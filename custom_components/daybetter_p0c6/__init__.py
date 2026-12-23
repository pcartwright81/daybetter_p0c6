from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import DayBetterApiClient
from .const import CONF_TOKEN, CONF_USER_GROUP, DOMAIN
from .coordinator import DayBetterDataUpdateCoordinator, normalize_registry_connections

_LOGGER = logging.getLogger(__name__)

type DayBetterConfigEntry = ConfigEntry[DayBetterDataUpdateCoordinator]

PLATFORMS: list[Platform] = [Platform.LIGHT, Platform.SELECT, Platform.NUMBER]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


def _async_cleanup_bluetooth_connections(
    hass: HomeAssistant, entry: DayBetterConfigEntry
) -> None:
    """Deduplicate legacy case-variant Bluetooth MAC connections on setup."""
    device_registry = dr.async_get(hass)
    if device_registry is None:
        return
    for dev_entry in dr.async_entries_for_config_entry(device_registry, entry.entry_id):
        cleaned = normalize_registry_connections(set(dev_entry.connections))
        if cleaned == dev_entry.connections or (
            not dev_entry.identifiers and not cleaned
        ):
            continue
        try:
            device_registry.async_update_device(
                dev_entry.id,
                new_connections=cleaned,
            )
        except (ValueError, HomeAssistantError) as err:
            _LOGGER.warning(
                "Could not normalize Device Registry Bluetooth connections for device %s: %s",
                dev_entry.id,
                err,
            )


async def async_setup_entry(hass: HomeAssistant, entry: DayBetterConfigEntry) -> bool:
    """Set up DayBetter P0C6 from a config entry."""
    session = async_get_clientsession(hass)
    api = DayBetterApiClient(session, token=entry.data[CONF_TOKEN])
    coordinator = DayBetterDataUpdateCoordinator(
        hass=hass,
        config_entry=entry,
        api=api,
        session=session,
        user_group=int(entry.data[CONF_USER_GROUP]),
    )

    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    _async_cleanup_bluetooth_connections(hass, entry)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    async def _async_stop_ws(_event: Event) -> None:
        await coordinator.async_stop_websocket()

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _async_stop_ws)
    )
    coordinator.async_start_websocket()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: DayBetterConfigEntry) -> bool:
    """Unload a DayBetter P0C6 config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        await entry.runtime_data.async_stop_websocket()
    return unload_ok


async def async_remove_config_entry_device(
    hass: HomeAssistant,
    config_entry: DayBetterConfigEntry,
    device_entry: dr.DeviceEntry,
) -> bool:
    """Allow removing a stale device from the registry when it is no longer present."""
    if config_entry.state is not ConfigEntryState.LOADED:
        return True
    coordinator = config_entry.runtime_data
    active_ids = {str(device_id) for device_id in (coordinator.data or {})}
    return not any(
        domain == DOMAIN and identifier in active_ids
        for domain, identifier in device_entry.identifiers
    )
