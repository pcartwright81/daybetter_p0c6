from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant

from . import DayBetterConfigEntry
from .const import CONF_EMAIL, CONF_TOKEN, CONF_USER_GROUP

TO_REDACT = {CONF_TOKEN, CONF_EMAIL, CONF_USER_GROUP, "mac", "wlan_mac", "topic"}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: DayBetterConfigEntry
) -> dict[str, Any]:
    """Return redacted diagnostics for a DayBetter P0C6 config entry."""
    redacted_entry = async_redact_data(dict(entry.data), TO_REDACT)
    if entry.state is not ConfigEntryState.LOADED:
        return {
            "entry": redacted_entry,
            "state": str(entry.state),
        }

    coordinator = entry.runtime_data
    devices_summary = {
        str(device_id): {
            "name": device.name,
            "mold_pid": device.mold_pid,
            "online": device.online,
            "is_on": device.is_on,
            "rgb_color": device.rgb_color,
            "brightness": device.brightness,
            "effect": device.effect,
            "effect_category": device.effect_category,
            "effect_speed": device.effect_speed,
            "last_ack": device.last_ack,
            "mac": device.mac,
            "wlan_mac": device.wlan_mac,
            "topic": device.topic,
        }
        for device_id, device in (coordinator.data or {}).items()
    }
    return {
        "entry": redacted_entry,
        "state": str(entry.state),
        "last_update_success": getattr(coordinator, "last_update_success", True),
        "websocket": {
            "connected": coordinator.ws_client.is_connected,
            "subscribed_topics_count": len(coordinator.ws_client.subscribed_topics),
        },
        "cached_effect_pids": {
            pid: len(catalog.flat)
            for pid, catalog in coordinator.effects_by_pid.items()
        },
        "devices": async_redact_data(devices_summary, TO_REDACT),
    }
