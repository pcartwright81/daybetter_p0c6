from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
import pytest

from custom_components.daybetter_p0c6.api import (
    EMPTY_EFFECT_CATALOG,
    DayBetterDevice,
    EffectCatalog,
)
from custom_components.daybetter_p0c6.coordinator import DayBetterDataUpdateCoordinator
from custom_components.daybetter_p0c6.websocket import redact_token


class _FakeWebSocket:
    def __init__(
        self,
        *,
        fail_send_json: Exception | None = None,
        fail_send_str: Exception | None = None,
        messages: list[Any] | None = None,
    ) -> None:
        self.closed = False
        self.sent_json: list[dict[str, Any]] = []
        self.sent_str: list[str] = []
        self.fail_send_json = fail_send_json
        self.fail_send_str = fail_send_str
        self._messages = list(messages or [])

    async def send_json(self, data: dict[str, Any]) -> None:
        if self.fail_send_json is not None:
            raise self.fail_send_json
        self.sent_json.append(data)

    async def send_str(self, data: str) -> None:
        if self.fail_send_str is not None:
            raise self.fail_send_str
        self.sent_str.append(data)

    async def close(self) -> None:
        self.closed = True

    async def __aenter__(self) -> _FakeWebSocket:
        return self

    async def __aexit__(self, *args: object) -> None:
        self.closed = True

    def __aiter__(self) -> _FakeWebSocket:
        return self

    async def __anext__(self) -> Any:
        if not self._messages or self.closed:
            raise StopAsyncIteration
        return self._messages.pop(0)


class _FakeApi:
    def __init__(self, *, empty_catalog: bool = False) -> None:
        self.token = "tok_test_secret_123"
        self.power_calls: list[tuple[int, bool]] = []
        self.effects_calls = 0
        self.empty_catalog = empty_catalog
        self.devices: list[DayBetterDevice] = [
            DayBetterDevice(
                device_id=100002,
                topic="DEVTOPIC0002",
                name="Desk Lamp",
                online=False,
                is_on=False,
                mac="AA:BB:CC:DD:EE:03",
                wlan_mac="AA:BB:CC:DD:EE:04",
                mold_pid="P0C6",
            )
        ]

    async def async_get_devices(self, group_id: int) -> list[DayBetterDevice]:
        return [
            DayBetterDevice(
                device_id=d.device_id,
                topic=d.topic,
                name=d.name,
                online=d.online,
                is_on=d.is_on,
                mac=d.mac,
                wlan_mac=d.wlan_mac,
                mold_pid=d.mold_pid,
            )
            for d in self.devices
        ]

    async def async_get_effect_catalog(self, device_pid: str) -> EffectCatalog:
        self.effects_calls += 1
        if self.empty_catalog:
            return EMPTY_EFFECT_CATALOG
        return EffectCatalog.from_categories(
            {
                "Classic": {"Flow": "A009082A070200"},
                "Festival": {"Christmas": "A009042270FF"},
                "Moods": {"Pleasure": "A0090428F0F8"},
            }
        )

    async def async_set_power(self, device_id: int, is_on: bool) -> None:
        self.power_calls.append((device_id, is_on))


async def _make_coordinator(
    *, empty_catalog: bool = False
) -> tuple[DayBetterDataUpdateCoordinator, _FakeApi, _FakeWebSocket]:
    api = _FakeApi(empty_catalog=empty_catalog)
    ws = _FakeWebSocket()
    coordinator = DayBetterDataUpdateCoordinator(
        hass=HomeAssistant(),
        config_entry=ConfigEntry(),
        api=api,  # type: ignore[arg-type]
        session=None,  # type: ignore[arg-type]
        user_group=1000001,
    )
    coordinator.ws_client._ws = ws  # type: ignore[assignment]
    coordinator.data = await coordinator._async_update_data()
    return coordinator, api, ws


async def test_ws_inbound_availability_and_acks_do_not_reset_poll_timer() -> None:
    coordinator, _, _ = await _make_coordinator()
    device = coordinator.data[100002]
    assert device.online is False
    initial_set_updated = coordinator.updated_count

    coordinator.handle_ws_message("heart")
    assert device.online is False

    coordinator.handle_ws_message(
        json.dumps(
            {
                "code": "1",
                "data": {
                    "desired": {"data": "1", "type": "4"},
                    "deviceName": "DEVTOPIC0002",
                },
            }
        )
    )
    assert coordinator.data[100002].online is True
    assert coordinator.updated_count == initial_set_updated
    assert coordinator.listener_notified_count >= 1

    coordinator.handle_ws_message(
        json.dumps(
            {
                "code": "1",
                "data": {
                    "desired": {"data": "0", "type": "4"},
                    "deviceName": "DEVTOPIC0002",
                },
            }
        )
    )
    assert coordinator.data[100002].online is True

    coordinator.handle_ws_message(
        json.dumps(
            {
                "code": "1",
                "data": {
                    "desired": {"data": "a1040401a119", "type": 2},
                    "deviceName": "DEVTOPIC0002",
                },
            }
        )
    )
    assert coordinator.data[100002].last_ack == "A1040401A119"


async def test_ws_command_dispatch_rgb_effect_speed_and_raw() -> None:
    coordinator, _, ws = await _make_coordinator()
    ws.sent_json.clear()

    await coordinator.async_set_rgb(100002, (0x66, 0x66, 0xFF), brightness=255)
    assert len(ws.sent_json) == 1
    rgb_msg = ws.sent_json[0]
    assert rgb_msg["topic"] == "DEVTOPIC0002"
    assert rgb_msg["type"] == 2
    assert rgb_msg["groupId"] == ""
    assert rgb_msg["classify"] == 0
    assert rgb_msg["data"] == "A0041A6666FF0102030405060708090A0B0C0D0E0F10111213144FC1"
    assert coordinator.data[100002].is_on is True
    assert coordinator.data[100002].rgb_color == (0x66, 0x66, 0xFF)

    await coordinator.async_set_effect(100002, "Festival: Christmas")
    assert ws.sent_json[1]["data"] == "A009042270FF"
    assert coordinator.data[100002].effect == "Festival: Christmas"
    assert coordinator.data[100002].effect_category == "Festival"

    await coordinator.async_set_effect_category(100002, "Classic")
    await coordinator.async_set_category_effect(100002, "Flow")
    assert ws.sent_json[2]["data"].startswith("A009082A07020032")

    # Speed update while ON sends updated frame
    await coordinator.async_set_effect_speed(100002, 80)
    assert coordinator.data[100002].effect_speed == 80
    assert ws.sent_json[3]["data"].startswith("A009082A07020050")

    await coordinator.async_send_raw_command(100002, "a0 10 04 01 e0 e1")
    assert ws.sent_json[4]["data"] == "A0100401E0E1"

    with pytest.raises(HomeAssistantError):
        await coordinator.async_send_raw_command(100002, "NOT_HEX")

    with pytest.raises(HomeAssistantError):
        await coordinator.async_send_raw_command(100002, "AA" * 513)


async def test_brightness_zero_preserved_and_speed_guards() -> None:
    coordinator, _, ws = await _make_coordinator()
    ws.sent_json.clear()

    # Zero brightness must not jump to 255 on subsequent RGB update
    await coordinator.async_set_rgb(100002, (100, 100, 100), brightness=0)
    assert coordinator.data[100002].brightness == 0
    await coordinator.async_set_rgb(100002, (200, 50, 50), brightness=None)
    assert coordinator.data[100002].brightness == 0
    assert ws.sent_json[-1]["data"].startswith("A0041A000000")

    # Speed change while OFF must NOT send WS command or accidentally power on
    await coordinator.async_set_effect(100002, "Classic: Flow")
    await coordinator.async_set_power(100002, False)
    ws.sent_json.clear()
    await coordinator.async_set_effect_speed(100002, 90)
    assert ws.sent_json == []
    assert coordinator.data[100002].effect_speed == 90
    assert coordinator.data[100002].is_on is False

    # Speed change while ON rolls back (does not mutate) if WS send fails
    await coordinator.async_set_power(100002, True)
    ws.fail_send_json = ConnectionResetError("broken pipe")
    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_effect_speed(100002, 25)
    assert coordinator.data[100002].effect_speed == 90


async def test_ws_power_fallback_to_rest_and_status_dump_parsing() -> None:
    coordinator, api, ws = await _make_coordinator()
    ws.sent_json.clear()

    await coordinator.async_set_power(100002, True)
    assert ws.sent_json[0]["data"] == "A0110401B121"
    assert coordinator.data[100002].is_on is True

    # Mid-flight WS failure falls back to REST seamlessly
    ws.fail_send_json = OSError("socket down")
    await coordinator.async_set_power(100002, False)
    assert api.power_calls == [(100002, False)]
    assert coordinator.data[100002].is_on is False

    status_dump = (
        "A1106C01C8006432320000"
        + "FF0FE764" * 20
        + "01000001010002140058010000020000014852"
    )
    coordinator.handle_ws_message(
        json.dumps(
            {
                "code": "1",
                "data": {
                    "desired": {"data": status_dump, "type": 2},
                    "deviceName": "DEVTOPIC0002",
                },
            }
        )
    )
    device = coordinator.data[100002]
    assert device.is_on is True
    assert device.brightness == 255
    assert device.rgb_color == (255, 15, 231)


async def test_empty_catalog_not_cached_and_topic_pruning() -> None:
    coordinator, api, ws = await _make_coordinator(empty_catalog=True)
    assert api.effects_calls == 1
    assert "P0C6" not in coordinator.effects_by_pid

    # Subsequent refresh retries and caches once non-empty
    api.empty_catalog = False
    coordinator.data = await coordinator._async_update_data()
    assert api.effects_calls == 2
    assert "P0C6" in coordinator.effects_by_pid

    # Removing device prunes topic mapping and unsubscribes on WS
    ws.sent_json.clear()
    api.devices.clear()
    coordinator.data = await coordinator._async_update_data()
    assert coordinator._topic_to_device_id == {}
    assert any(
        msg.get("type") == 1 and msg.get("topic") == "DEVTOPIC0002"
        for msg in ws.sent_json
    )


async def test_update_preserves_runtime_state_and_caches_effects() -> None:
    coordinator, api, _ = await _make_coordinator()
    await coordinator.async_set_rgb(100002, (0x99, 0x33, 0xFF), brightness=200)
    assert api.effects_calls == 1

    refreshed = await coordinator._async_update_data()
    assert api.effects_calls == 1
    assert refreshed[100002].rgb_color == (0x99, 0x33, 0xFF)
    assert refreshed[100002].brightness == 200


async def test_ws_heartbeat_failure_does_not_kill_loop_and_401_triggers_reauth(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(
        "custom_components.daybetter_p0c6.websocket.WS_HEARTBEAT_INTERVAL", 0.01
    )
    monkeypatch.setattr(
        "custom_components.daybetter_p0c6.websocket.WS_RECONNECT_MIN_DELAY", 0.01
    )

    attempts = 0
    captured_urls: list[str] = []

    class _LoopSession:
        def ws_connect(self, url: str, **kwargs: Any) -> Any:
            nonlocal attempts
            attempts += 1
            captured_urls.append(url)
            if attempts == 1:
                # First connection: heartbeat fails immediately, socket closes, loop MUST survive and reconnect!
                class _HangingWs(_FakeWebSocket):
                    async def __anext__(self) -> Any:
                        while not self.closed:
                            await asyncio.sleep(0.005)
                        raise StopAsyncIteration

                return _HangingWs(fail_send_str=ConnectionResetError("hb failed"))

            # Second connection: 401 triggers reauth and stops loop cleanly
            class _ReqInfo:
                real_url = url

            raise aiohttp.WSServerHandshakeError(
                request_info=_ReqInfo(),  # type: ignore[arg-type]
                history=(),
                status=401,
                message=f"Unauthorized at {url}",
            )

    api = _FakeApi()
    api.token = "secret/token?foo=bar"
    entry = ConfigEntry()
    coordinator = DayBetterDataUpdateCoordinator(
        hass=HomeAssistant(),
        config_entry=entry,
        api=api,  # type: ignore[arg-type]
        session=_LoopSession(),  # type: ignore[arg-type]
        user_group=1000001,
    )

    with caplog.at_level(logging.DEBUG):
        await coordinator.ws_client._async_ws_loop()

    assert attempts == 2
    assert entry.reauth_started is True
    # Token must be percent-encoded in URL and never logged in plaintext
    assert "secret%2Ftoken%3Ffoo%3Dbar" in captured_urls[0]
    assert "secret/token?foo=bar" not in caplog.text
    assert "secret%2Ftoken%3Ffoo%3Dbar" not in caplog.text
    assert (
        redact_token("err wss://a.dbiot.org/iot/abc", "abc")
        == "err wss://a.dbiot.org/iot/[REDACTED]"
    )
