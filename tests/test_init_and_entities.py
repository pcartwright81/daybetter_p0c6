from __future__ import annotations

from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    LightEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_platform
import pytest
import voluptuous as vol

from custom_components.daybetter_p0c6 import (
    async_remove_config_entry_device,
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
    assert light.device_info is not None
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


async def test_send_raw_command_registered_as_light_entity_service() -> None:
    hass = HomeAssistant()
    coordinator = _make_coordinator_with_data({100001: _make_device(100001)})
    entry = coordinator.config_entry
    entry.runtime_data = coordinator

    sent: list[tuple[int, str]] = []

    async def _fake_send(device_id: int, hex_data: str) -> None:
        sent.append((device_id, hex_data))

    coordinator.async_send_raw_command = _fake_send  # type: ignore[method-assign]

    added_lights: list[DayBetterLightEntity] = []
    await async_setup_light(hass, entry, lambda ents: added_lights.extend(ents))

    platform = entity_platform.async_get_current_platform()
    assert SERVICE_SEND_RAW_COMMAND in platform.registered_services
    schema_dict, method_name = platform.registered_services[SERVICE_SEND_RAW_COMMAND]
    assert method_name == "async_send_raw_command"

    validator = vol.Schema(schema_dict)
    validated = validator({ATTR_HEX_DATA: "a0 10 04 01 e0 e1"})
    assert validated == {ATTR_HEX_DATA: "A0100401E0E1"}

    # Control whitespace or non-hex rejected up front by service schema
    with pytest.raises(vol.Invalid):
        validator({ATTR_HEX_DATA: "A0\n10\t0401E0E1"})
    with pytest.raises(vol.Invalid):
        validator({ATTR_HEX_DATA: "NOT_HEX"})

    await added_lights[0].async_send_raw_command(validated[ATTR_HEX_DATA])
    assert sent == [(100001, "A0100401E0E1")]


async def test_light_turn_on_rereads_device_and_number_rounds_speed() -> None:
    device = _make_device(100001)
    device.is_on = False
    device.rgb_color = (10, 20, 30)
    coordinator = _make_coordinator_with_data({100001: device})

    recorded_rgb: list[tuple[int, tuple[int, int, int], int | None]] = []
    recorded_speed: list[tuple[int, int]] = []

    async def _fake_power(device_id: int, is_on: bool) -> None:
        # Simulate a status dump updating RGB while power command was in flight
        updated = _make_device(device_id)
        updated.is_on = is_on
        updated.rgb_color = (50, 100, 150)
        coordinator.data[device_id] = updated

    async def _fake_rgb(
        device_id: int, rgb: tuple[int, int, int], brightness: int | None = None
    ) -> None:
        recorded_rgb.append((device_id, rgb, brightness))

    async def _fake_speed(device_id: int, speed: int) -> None:
        recorded_speed.append((device_id, speed))

    coordinator.async_set_power = _fake_power  # type: ignore[method-assign]
    coordinator.async_set_rgb = _fake_rgb  # type: ignore[method-assign]
    coordinator.async_set_effect_speed = _fake_speed  # type: ignore[method-assign]

    light = DayBetterLightEntity(coordinator, 100001)
    await light.async_turn_on(**{ATTR_BRIGHTNESS: 128})
    assert recorded_rgb == [(100001, (50, 100, 150), 128)]

    speed_num = DayBetterEffectSpeedNumber(coordinator, 100001)
    await speed_num.async_set_native_value(49.9)
    assert recorded_speed == [(100001, 50)]


def test_select_current_option_supports_colon_in_category() -> None:
    device = _make_device(100001)
    device.effect_category = "Moods: Night"
    device.effect = "Moods: Night: Calm"
    coordinator = _make_coordinator_with_data({100001: device})
    coordinator.effects_by_pid["P0C6"] = EffectCatalog.from_categories(
        {"Moods: Night": {"Calm": "A0090428F0F8"}}
    )
    eff_select = DayBetterEffectSelect(coordinator, 100001)
    assert eff_select.current_option == "Calm"


async def test_setup_entry_unload_and_remove_stale_device(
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
    # Only the EVENT_HOMEASSISTANT_STOP unsub callback is registered (no duplicate WS stop)
    assert len(entry.on_unload_callbacks) == 1

    # Active device cannot be removed; stale device can be removed
    active_dev = dr.DeviceEntry(identifiers={(DOMAIN, "100001")})
    stale_dev = dr.DeviceEntry(identifiers={(DOMAIN, "999999")})
    assert await async_remove_config_entry_device(hass, entry, active_dev) is False
    assert await async_remove_config_entry_device(hass, entry, stale_dev) is True

    # Failed unload must NOT stop WebSocket
    hass.config_entries.unload_result = False
    assert await async_unload_entry(hass, entry) is False
    assert ws_stopped == 0

    # Successful unload stops WebSocket exactly once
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
    assert diag["last_update_success"] is True


async def test_unloaded_entry_diagnostics_and_device_removal_safe() -> None:
    from homeassistant.config_entries import ConfigEntryState

    hass = HomeAssistant()
    unloaded = ConfigEntry(
        data={CONF_TOKEN: "secret_tok", CONF_USER_GROUP: 1000001},
        state=ConfigEntryState.SETUP_ERROR,
    )
    diag = await async_get_config_entry_diagnostics(hass, unloaded)
    assert diag["entry"][CONF_TOKEN] == "**REDACTED**"
    assert diag["state"] == "setup_error"

    dev = dr.DeviceEntry(identifiers={(DOMAIN, "100001")})
    assert await async_remove_config_entry_device(hass, unloaded, dev) is True


async def test_entity_removal_allows_rediscovery_device_info_refreshes_and_empty_select_unavailable() -> (
    None
):
    from dataclasses import dataclass

    @dataclass
    class _FakeRegEntry:
        disabled: bool

    hass = HomeAssistant()
    coordinator = _make_coordinator_with_data({100001: _make_device(100001)})
    coordinator.hass = hass
    entry = coordinator.config_entry
    entry.runtime_data = coordinator

    # Register existing DeviceEntry and verify coordinator syncs rename to Device Registry
    device_registry = dr.async_get(hass)
    device_registry.add_device(
        dr.DeviceEntry(
            id="dev_100001",
            identifiers={(DOMAIN, "100001")},
            name="Lamp 100001",
            model="P0C6",
        )
    )
    coordinator.data[100001].name = "Renamed Lamp"
    coordinator._async_sync_device_registry(coordinator.data[100001])
    updated_dev = device_registry.async_get_device(identifiers={(DOMAIN, "100001")})
    assert updated_dev is not None
    assert updated_dev.name == "Renamed Lamp"

    # Disabling a light entity must NOT discard device_id from known_ids
    added_lights: list[DayBetterLightEntity] = []
    await async_setup_light(hass, entry, lambda ents: added_lights.extend(ents))
    assert len(added_lights) == 1
    added_lights[0].registry_entry = _FakeRegEntry(disabled=True)
    await added_lights[0].async_will_remove_from_hass()
    coordinator.async_update_listeners()
    assert len(added_lights) == 1

    # On multi-entity select platform, removing ONLY one select must NOT re-add both selects;
    # removing BOTH (non-disabled) discards device_id so re-discovery works cleanly.
    added_selects: list[Any] = []
    await async_setup_select(hass, entry, lambda ents: added_selects.extend(ents))
    assert len(added_selects) == 2
    await added_selects[0].async_will_remove_from_hass()
    coordinator.async_update_listeners()
    assert len(added_selects) == 2
    await added_selects[1].async_will_remove_from_hass()
    coordinator.async_update_listeners()
    assert len(added_selects) == 4

    # Select entities report unavailable when catalog has no effects
    coordinator.effects_by_pid.clear()
    cat_select = DayBetterEffectCategorySelect(coordinator, 100001)
    eff_select = DayBetterEffectSelect(coordinator, 100001)
    assert cat_select.available is False
    assert eff_select.available is False


async def test_device_registry_collision_and_partial_disable_order_safe() -> None:
    from dataclasses import dataclass

    @dataclass
    class _FakeRegEntry:
        disabled: bool

    hass = HomeAssistant()
    coordinator = _make_coordinator_with_data({100001: _make_device(100001)})
    coordinator.hass = hass
    entry = coordinator.config_entry
    entry.runtime_data = coordinator

    # Existing device has an external connection, while another device owns the colliding MAC
    device_registry = dr.async_get(hass)
    device_registry.add_device(
        dr.DeviceEntry(
            id="dev_100001",
            identifiers={(DOMAIN, "100001")},
            name="Old Name",
            model="P0C6",
            connections={("other", "ext-1")},
        )
    )
    device_registry.add_device(
        dr.DeviceEntry(
            id="dev_other",
            identifiers={("router", "r1")},
            connections={(dr.CONNECTION_NETWORK_MAC, "AA:BB:CC:DD:EE:02")},
        )
    )

    # Collision must NOT crash sync, must still update name, and must preserve existing connections
    coordinator.data[100001].name = "Updated Despite Collision"
    coordinator._async_sync_device_registry(coordinator.data[100001])
    dev = device_registry.async_get_device(identifiers={(DOMAIN, "100001")})
    assert dev is not None
    assert dev.name == "Updated Despite Collision"
    assert ("other", "ext-1") in dev.connections

    # Disable select #1, then remove select #2 (non-disabled): must NOT re-add both selects
    added_selects: list[Any] = []
    await async_setup_select(hass, entry, lambda ents: added_selects.extend(ents))
    assert len(added_selects) == 2
    added_selects[0].registry_entry = _FakeRegEntry(disabled=True)
    await added_selects[0].async_will_remove_from_hass()
    await added_selects[1].async_will_remove_from_hass()
    coordinator.async_update_listeners()
    assert len(added_selects) == 2


async def test_setup_entry_deduplicates_legacy_bluetooth_connections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass = HomeAssistant()
    entry = ConfigEntry(
        data={CONF_TOKEN: "tok", CONF_USER_GROUP: 1000001},
        entry_id="e_bt",
    )
    device_registry = dr.async_get(hass)
    device_registry.add_device(
        dr.DeviceEntry(
            id="dev_lamp_1",
            identifiers={(DOMAIN, "100001")},
            config_entries={"e_bt"},
            connections={
                (dr.CONNECTION_NETWORK_MAC, "c0:50:6c:f6:73:d8"),
                (dr.CONNECTION_BLUETOOTH, "c0:50:6c:f6:73:da"),
                (dr.CONNECTION_BLUETOOTH, "C0:50:6C:F6:73:DA"),
                ("other", "ext-1"),
            },
        )
    )
    device_registry.add_device(
        dr.DeviceEntry(
            id="dev_lamp_2",
            identifiers={(DOMAIN, "100002")},
            config_entries={"e_bt"},
            connections={
                (dr.CONNECTION_BLUETOOTH, "aa-bb-cc-dd-ee-11"),
                (dr.CONNECTION_BLUETOOTH, "00:00:00:00:00:00"),
                (dr.CONNECTION_BLUETOOTH, "12345678-1234-1234-1234-1234567890AB"),
            },
        )
    )
    device_registry.add_device(
        dr.DeviceEntry(
            id="dev_unrelated",
            identifiers={("other_domain", "999")},
            config_entries={"other_entry"},
            connections={(dr.CONNECTION_BLUETOOTH, "aa:bb:cc:11:22:33")},
        )
    )

    async def _fake_update(
        self: DayBetterDataUpdateCoordinator,
    ) -> dict[int, DayBetterDevice]:
        return {100001: _make_device(100001)}

    monkeypatch.setattr(
        DayBetterDataUpdateCoordinator, "_async_update_data", _fake_update
    )
    monkeypatch.setattr(
        DayBetterDataUpdateCoordinator, "async_start_websocket", lambda self: None
    )

    assert await async_setup_entry(hass, entry) is True

    lamp_1 = device_registry.async_get_device(identifiers={(DOMAIN, "100001")})
    assert lamp_1 is not None
    assert lamp_1.connections == {
        (dr.CONNECTION_NETWORK_MAC, "c0:50:6c:f6:73:d8"),
        (dr.CONNECTION_BLUETOOTH, "C0:50:6C:F6:73:DA"),
        ("other", "ext-1"),
    }

    lamp_2 = device_registry.async_get_device(identifiers={(DOMAIN, "100002")})
    assert lamp_2 is not None
    assert lamp_2.connections == {
        (dr.CONNECTION_BLUETOOTH, "AA:BB:CC:DD:EE:11"),
        (dr.CONNECTION_BLUETOOTH, "12345678-1234-1234-1234-1234567890AB"),
    }

    unrelated = device_registry.async_get_device(identifiers={("other_domain", "999")})
    assert unrelated is not None
    assert unrelated.connections == {(dr.CONNECTION_BLUETOOTH, "aa:bb:cc:11:22:33")}


async def test_setup_entry_bluetooth_cleanup_handles_collision_gracefully(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass = HomeAssistant()
    entry = ConfigEntry(
        data={CONF_TOKEN: "tok", CONF_USER_GROUP: 1000001},
        entry_id="e_collide",
    )
    device_registry = dr.async_get(hass)
    device_registry.add_device(
        dr.DeviceEntry(
            id="dev_lamp_1",
            identifiers={(DOMAIN, "100001")},
            config_entries={"e_collide"},
            connections={(dr.CONNECTION_BLUETOOTH, "c0:50:6c:f6:73:da")},
        )
    )
    device_registry.add_device(
        dr.DeviceEntry(
            id="dev_other",
            identifiers={("bluetooth", "other")},
            config_entries={"other_entry"},
            connections={(dr.CONNECTION_BLUETOOTH, "C0:50:6C:F6:73:DA")},
        )
    )

    async def _fake_update(
        self: DayBetterDataUpdateCoordinator,
    ) -> dict[int, DayBetterDevice]:
        return {100001: _make_device(100001)}

    monkeypatch.setattr(
        DayBetterDataUpdateCoordinator, "_async_update_data", _fake_update
    )
    monkeypatch.setattr(
        DayBetterDataUpdateCoordinator, "async_start_websocket", lambda self: None
    )

    assert await async_setup_entry(hass, entry) is True
    lamp_1 = device_registry.async_get_device(identifiers={(DOMAIN, "100001")})
    assert lamp_1 is not None
    assert lamp_1.connections == {(dr.CONNECTION_BLUETOOTH, "c0:50:6c:f6:73:da")}


async def test_coordinator_sync_deduplicates_stale_bluetooth_connections() -> None:
    hass = HomeAssistant()
    coordinator = _make_coordinator_with_data({100001: _make_device(100001)})
    coordinator.hass = hass

    device_registry = dr.async_get(hass)
    device_registry.add_device(
        dr.DeviceEntry(
            id="dev_100001",
            identifiers={(DOMAIN, "100001")},
            name="Old Name",
            model="P0C6",
            connections={
                (dr.CONNECTION_BLUETOOTH, "aa:bb:cc:dd:ee:01"),
                ("other", "ext-1"),
            },
        )
    )

    coordinator._async_sync_device_registry(coordinator.data[100001])
    dev = device_registry.async_get_device(identifiers={(DOMAIN, "100001")})
    assert dev is not None
    assert dev.connections == {
        (dr.CONNECTION_NETWORK_MAC, "AA:BB:CC:DD:EE:02"),
        (dr.CONNECTION_BLUETOOTH, "AA:BB:CC:DD:EE:01"),
        ("other", "ext-1"),
    }


async def test_entities_preserve_ha_entity_async_on_remove() -> None:
    hass = HomeAssistant()
    coordinator = _make_coordinator_with_data(
        {100001: _make_device(100001), 100002: _make_device(100002)}
    )
    entry = coordinator.config_entry
    entry.runtime_data = coordinator

    added_lights: list[DayBetterLightEntity] = []
    added_selects: list[Any] = []
    added_numbers: list[DayBetterEffectSpeedNumber] = []

    await async_setup_light(hass, entry, lambda ents: added_lights.extend(ents))
    await async_setup_select(hass, entry, lambda ents: added_selects.extend(ents))
    await async_setup_number(hass, entry, lambda ents: added_numbers.extend(ents))

    all_entities = [*added_lights, *added_selects, *added_numbers]
    assert len(all_entities) == 8

    # Home Assistant's EntityPlatform._async_add_entity calls entity.async_on_remove()
    # on every added entity; shadowing Entity._on_remove breaks all platforms at setup.
    platform_removed: list[str] = []
    for entity in all_entities:
        uid = entity._attr_unique_id or ""
        entity.async_on_remove(lambda u=uid: platform_removed.append(u))

    for entity in all_entities:
        await entity.async_will_remove_from_hass()
        entity._call_on_remove_callbacks()

    assert len(platform_removed) == 8
    # Removing all entities without disabled flag still allows dynamic re-discovery
    coordinator.async_update_listeners()
    assert len(added_lights) == 4
    assert len(added_selects) == 8
    assert len(added_numbers) == 4
