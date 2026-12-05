from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.components.light import LightEntityFeature
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import ATTR_ENTITY_ID, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
import pytest

from custom_components.daybetter_p0c6 import (
    async_setup,
    async_setup_entry,
    async_unload_entry,
)
from custom_components.daybetter_p0c6.api import DayBetterDevice, EffectCatalog
from custom_components.daybetter_p0c6.const import (
    ATTR_HEX_DATA,
    CONF_EMAIL,
    CONF_TOKEN,
    CONF_USER_GROUP,
    DOMAIN,
    SERVICE_SEND_RAW_COMMAND,
)
from custom_components.daybetter_p0c6.coordinator import DayBetterDataUpdateCoordinator
from custom_components.daybetter_p0c6.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.daybetter_p0c6.light import (
    DayBetterLightEntity,
    async_setup_entry as async_setup_light,
)
from custom_components.daybetter_p0c6.number import (
    DayBetterEffectSpeedNumber,
    async_setup_entry as async_setup_number,
)
from custom_components.daybetter_p0c6.select import (
    DayBetterEffectCategorySelect,
    DayBetterEffectSelect,
    async_setup_entry as async_setup_select,
)


@dataclass
class _FakeEntityEntry:
    entity_id: str
    platform: str
    domain: str
    unique_id: str
    config_entry_id: str | None


class _FakeEntityRegistry:
    def __init__(self, entries: dict[str, _FakeEntityEntry]) -> None:
        self._entries = entries

    def async_get(self, entity_id: str) -> _FakeEntityEntry | None:
        return self._entries.get(entity_id)


def _make_device(device_id: int = 100001) -> DayBetterDevice:
    return DayBetterDevice(
        device_id=device_id,
        topic=f"DEVTOPIC{device_id}",
        name=f"Lamp {device_id}",
        online=True,
        is_on=True,
        mac="AA:BB:CC:DD:EE:01",
        wlan_mac="AA:BB:CC:DD:EE:02",
        mold_pid="P0C6",
        rgb_color=(255, 128, 0),
        brightness=200,
        effect="Classic: Flow",
        effect_category="Classic",
        effect_speed=60,
        last_ack="A1040401A119",
    )


def _make_coordinator_with_data(
    devices: dict[int, DayBetterDevice] | None,
) -> DayBetterDataUpdateCoordinator:
    hass = HomeAssistant()
    entry = ConfigEntry(
        data={
            CONF_TOKEN: "secret_token_val",
            CONF_USER_GROUP: 1000001,
            CONF_EMAIL: "user@example.com",
        }
    )
    coordinator = DayBetterDataUpdateCoordinator(
        hass=hass,
        config_entry=entry,
        api=None,  # type: ignore[arg-type]
        session=None,  # type: ignore[arg-type]
        user_group=1000001,
    )
    coordinator.data = devices  # type: ignore[assignment]
    coordinator.effects_by_pid["P0C6"] = EffectCatalog.from_categories(
        {"Classic": {"Flow": "A009082A070200"}, "Moods": {"Pleasure": "A0090428F0F8"}}
    )
    return coordinator


def test_entities_handle_none_data_and_missing_device_safely() -> None:
    device = _make_device(100001)
    coordinator = _make_coordinator_with_data({100001: device})

    light = DayBetterLightEntity(coordinator, 100001)
    cat_select = DayBetterEffectCategorySelect(coordinator, 100001)
    eff_select = DayBetterEffectSelect(coordinator, 100001)
    speed_num = DayBetterEffectSpeedNumber(coordinator, 100001)

    assert light.available is True
    assert light.supported_features == LightEntityFeature.EFFECT
    assert cat_select.current_option == "Classic"
    assert eff_select.current_option == "Flow"
    assert speed_num.native_value == 60.0
    assert ("mac", "AA:BB:CC:DD:EE:02") in light.device_info.connections
    assert ("bluetooth", "AA:BB:CC:DD:EE:01") in light.device_info.connections

    # Device removed from coordinator.data -> no KeyError anywhere
    coordinator.data = {}
    assert light.available is False
    assert light.is_on is None
    assert light.rgb_color is None
    assert light.brightness is None
    assert light.effect is None
    assert light.effect_list is None
    assert light.supported_features == LightEntityFeature(0)
    assert cat_select.options == []
    assert cat_select.current_option is None
    assert eff_select.options == []
    assert eff_select.current_option is None
    assert speed_num.native_value is None
    # Cached device_info remains accessible
    assert light.device_info.name == "Lamp 100001"

    # coordinator.data is None -> no TypeError anywhere
    coordinator.data = None  # type: ignore[assignment]
    assert light.available is False
    assert cat_select.available is False
    assert eff_select.available is False
    assert speed_num.available is False


async def test_platforms_dynamically_add_newly_discovered_devices() -> None:
    hass = HomeAssistant()
    coordinator = _make_coordinator_with_data({100001: _make_device(100001)})
    entry = coordinator.config_entry
    entry.runtime_data = coordinator

    added_lights: list[Any] = []
    added_selects: list[Any] = []
    added_numbers: list[Any] = []

    await async_setup_light(hass, entry, lambda ents: added_lights.extend(ents))
    await async_setup_select(hass, entry, lambda ents: added_selects.extend(ents))
    await async_setup_number(hass, entry, lambda ents: added_numbers.extend(ents))

    assert len(added_lights) == 1
    assert len(added_selects) == 2
    assert len(added_numbers) == 1

    # Simulate a second lamp appearing on a later poll
    coordinator.data[100002] = _make_device(100002)
    coordinator.async_update_listeners()

    assert len(added_lights) == 2
    assert len(added_selects) == 4
    assert len(added_numbers) == 2


async def test_send_raw_command_rejects_non_light_and_unloaded_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass = HomeAssistant()
    await async_setup(hass, {})

    coordinator = _make_coordinator_with_data({100001: _make_device(100001)})
    sent: list[tuple[int, str]] = []

    async def _fake_send(device_id: int, hex_data: str) -> None:
        sent.append((device_id, hex_data))

    coordinator.async_send_raw_command = _fake_send  # type: ignore[method-assign]

    loaded_entry = ConfigEntry(entry_id="e1", state=ConfigEntryState.LOADED)
    loaded_entry.runtime_data = coordinator
    unloaded_entry = ConfigEntry(entry_id="e2", state=ConfigEntryState.SETUP_ERROR)
    hass.config_entries.add_entry(loaded_entry)
    hass.config_entries.add_entry(unloaded_entry)

    registry = _FakeEntityRegistry(
        {
            "light.lamp_1": _FakeEntityEntry(
                "light.lamp_1", DOMAIN, Platform.LIGHT, f"{DOMAIN}_100001", "e1"
            ),
            "number.lamp_1_speed": _FakeEntityEntry(
                "number.lamp_1_speed",
                DOMAIN,
                Platform.NUMBER,
                f"{DOMAIN}_100001_effect_speed",
                "e1",
            ),
            "light.lamp_2": _FakeEntityEntry(
                "light.lamp_2", DOMAIN, Platform.LIGHT, f"{DOMAIN}_100002", "e2"
            ),
        }
    )
    monkeypatch.setattr(
        "custom_components.daybetter_p0c6.er.async_get", lambda _hass: registry
    )

    # Valid light call works
    await hass.services.async_call(
        DOMAIN,
        SERVICE_SEND_RAW_COMMAND,
        {ATTR_ENTITY_ID: "light.lamp_1", ATTR_HEX_DATA: "A0100401E0E1"},
    )
    assert sent == [(100001, "A0100401E0E1")]

    # Non-light entity from same domain raises clean HomeAssistantError (not ValueError)
    with pytest.raises(HomeAssistantError, match="not a daybetter_p0c6 light entity"):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SEND_RAW_COMMAND,
            {ATTR_ENTITY_ID: "number.lamp_1_speed", ATTR_HEX_DATA: "A0100401E0E1"},
        )

    # Unloaded config entry raises clean HomeAssistantError (not AttributeError on runtime_data)
    with pytest.raises(HomeAssistantError, match="not loaded"):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SEND_RAW_COMMAND,
            {ATTR_ENTITY_ID: "light.lamp_2", ATTR_HEX_DATA: "A0100401E0E1"},
        )


async def test_setup_entry_and_unload_entry_respect_unload_ok(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass = HomeAssistant()
    entry = ConfigEntry(
        data={CONF_TOKEN: "tok", CONF_USER_GROUP: 1000001},
        entry_id="e1",
    )

    ws_started = False
    ws_stopped = 0

    async def _fake_update(
        self: DayBetterDataUpdateCoordinator,
    ) -> dict[int, DayBetterDevice]:
        return {100001: _make_device(100001)}

    def _fake_start(self: DayBetterDataUpdateCoordinator) -> None:
        nonlocal ws_started
        ws_started = True

    async def _fake_stop(self: DayBetterDataUpdateCoordinator) -> None:
        nonlocal ws_stopped
        ws_stopped += 1

    monkeypatch.setattr(
        DayBetterDataUpdateCoordinator, "_async_update_data", _fake_update
    )
    monkeypatch.setattr(
        DayBetterDataUpdateCoordinator, "async_start_websocket", _fake_start
    )
    monkeypatch.setattr(
        DayBetterDataUpdateCoordinator, "async_stop_websocket", _fake_stop
    )

    assert await async_setup_entry(hass, entry) is True
    assert ws_started is True

    # Failed unload must NOT stop WebSocket or remove domain service
    hass.config_entries.unload_result = False
    assert await async_unload_entry(hass, entry) is False
    assert ws_stopped == 0
    assert hass.services.has_service(DOMAIN, SERVICE_SEND_RAW_COMMAND) is True

    # Successful unload stops WebSocket
    hass.config_entries.unload_result = True
    assert await async_unload_entry(hass, entry) is True
    assert ws_stopped == 1


async def test_diagnostics_redacts_sensitive_fields() -> None:
    coordinator = _make_coordinator_with_data({100001: _make_device(100001)})
    entry = coordinator.config_entry
    entry.runtime_data = coordinator

    diag = await async_get_config_entry_diagnostics(coordinator.hass, entry)
    assert diag["entry"][CONF_TOKEN] == "**REDACTED**"
    assert diag["entry"][CONF_EMAIL] == "**REDACTED**"
    assert diag["entry"][CONF_USER_GROUP] == "**REDACTED**"
    assert diag["devices"]["100001"]["mac"] == "**REDACTED**"
    assert diag["devices"]["100001"]["wlan_mac"] == "**REDACTED**"
    assert diag["devices"]["100001"]["topic"] == "**REDACTED**"
    assert diag["devices"]["100001"]["last_ack"] == "A1040401A119"
    assert diag["cached_effect_pids"] == {"P0C6": 2}
