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
    notified_after_online = coordinator.listener_notified_count
    assert notified_after_online >= 1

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

    # Non-status-dump ACK updates last_ack without triggering redundant listener fan-out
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
    assert coordinator.listener_notified_count == notified_after_online


async def test_ws_command_dispatch_rgb_effect_speed_and_raw() -> None:
    coordinator, _, ws = await _make_coordinator()
    await asyncio.sleep(0)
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
    await asyncio.sleep(0)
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
    await asyncio.sleep(0)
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


async def test_empty_catalog_cooldown_and_topic_pruning() -> None:
    coordinator, api, ws = await _make_coordinator(empty_catalog=True)
    await asyncio.sleep(0)
    assert api.effects_calls == 1
    assert "P0C6" not in coordinator.effects_by_pid

    # Immediate refresh within cooldown does NOT hammer the API
    api.empty_catalog = False
    coordinator.data = await coordinator._async_update_data()
    assert api.effects_calls == 1

    # Once cooldown expires, subsequent refresh retries and caches non-empty catalog
    coordinator._catalog_retry_after["P0C6"] = 0.0
    coordinator.data = await coordinator._async_update_data()
    await asyncio.sleep(0)
    assert api.effects_calls == 2
    assert "P0C6" in coordinator.effects_by_pid

    # Removing device prunes topic mapping and unsubscribes on WS
    ws.sent_json.clear()
    api.devices.clear()
    coordinator.data = await coordinator._async_update_data()
    await asyncio.sleep(0)
    assert coordinator._topic_to_device_id == {}
    assert any(
        msg.get("type") == 1 and msg.get("topic") == "DEVTOPIC0002"
        for msg in ws.sent_json
    )


async def test_update_reuses_device_in_place_preserving_concurrent_mutations() -> None:
    coordinator, api, _ = await _make_coordinator()
    await asyncio.sleep(0)
    original_device = coordinator.data[100002]
    await coordinator.async_set_rgb(100002, (0x99, 0x33, 0xFF), brightness=200)
    assert api.effects_calls == 1

    refreshed = await coordinator._async_update_data()
    await asyncio.sleep(0)
    assert api.effects_calls == 1
    # Same DayBetterDevice instance reused in place so in-flight commands never mutate stale copies
    assert refreshed[100002] is original_device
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
    monkeypatch.setattr(
        "custom_components.daybetter_p0c6.websocket.WS_RECONNECT_MAX_DELAY", 0.05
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
    # Path-pattern redaction works even if yarl normalizes percent encoding differently
    assert (
        redact_token("err wss://a.dbiot.org/iot/base64+tok=en==", "different")
        == "err wss://a.dbiot.org/iot/[REDACTED]"
    )


async def test_ws_send_timeout_redacts_token_and_message_callback_isolated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "custom_components.daybetter_p0c6.websocket.WS_SEND_TIMEOUT", 0.02
    )
    coordinator, api, _ = await _make_coordinator()
    await asyncio.sleep(0)
    api.token = "super_secret_tok"

    class _HangingSendWs(_FakeWebSocket):
        async def send_json(self, data: dict[str, Any]) -> None:
            await asyncio.sleep(5)

    hanging_ws = _HangingSendWs()
    coordinator.ws_client._ws = hanging_ws  # type: ignore[assignment]

    with pytest.raises(HomeAssistantError, match=r"Failed to send.*TimeoutError"):
        await coordinator.ws_client.async_send_json({"type": 2})
    assert hanging_ws.closed is True

    # Token inside send error message is redacted
    leaking_ws = _FakeWebSocket(
        fail_send_json=RuntimeError("boom wss://a.dbiot.org/iot/super_secret_tok")
    )
    coordinator.ws_client._ws = leaking_ws  # type: ignore[assignment]
    with pytest.raises(HomeAssistantError) as exc_info:
        await coordinator.ws_client.async_send_json({"type": 2})
    assert "super_secret_tok" not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)

    # Unhandled exception in on_message callback does NOT tear down the WebSocket
    received: list[str] = []

    def _flaky_on_message(raw: str) -> None:
        received.append(raw)
        if raw == "boom":
            raise RuntimeError("listener bug")

    class _Msg:
        def __init__(self, data: str) -> None:
            self.type = aiohttp.WSMsgType.TEXT
            self.data = data

    class _SingleSession:
        def ws_connect(self, url: str, **kwargs: Any) -> Any:
            return _FakeWebSocket(messages=[_Msg("boom"), _Msg("after")])

    ws_client = coordinator.ws_client
    ws_client._session = _SingleSession()  # type: ignore[assignment]
    ws_client._on_message = _flaky_on_message
    ws_client._stop_event.clear()

    async def _stop_after_first_loop(coro: Any, timeout: float) -> Any:
        coro.close()
        ws_client._stop_event.set()
        raise TimeoutError

    monkeypatch.setattr(
        "custom_components.daybetter_p0c6.websocket.asyncio.wait_for",
        _stop_after_first_loop,
    )
    await ws_client._async_ws_loop()
    assert received == ["boom", "after"]


async def test_ws_immediate_disconnect_escalates_backoff_and_stop_handles_errored_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "custom_components.daybetter_p0c6.websocket.WS_RECONNECT_MIN_DELAY", 1.0
    )
    monkeypatch.setattr(
        "custom_components.daybetter_p0c6.websocket.WS_RECONNECT_MAX_DELAY", 8.0
    )
    monkeypatch.setattr(
        "custom_components.daybetter_p0c6.websocket.WS_HEALTHY_CONNECTION_SECONDS", 30.0
    )
    monkeypatch.setattr(
        "custom_components.daybetter_p0c6.websocket.random.uniform", lambda _a, _b: 1.0
    )

    recorded_sleeps: list[float] = []
    attempts = 0

    class _ImmediateCloseSession:
        def ws_connect(self, url: str, **kwargs: Any) -> Any:
            nonlocal attempts
            attempts += 1
            return _FakeWebSocket(messages=[])

    async def _fake_wait_for(coro: Any, timeout: float) -> Any:
        coro.close()
        recorded_sleeps.append(timeout)
        if len(recorded_sleeps) >= 3:
            coordinator.ws_client._stop_event.set()
        raise TimeoutError

    monkeypatch.setattr(
        "custom_components.daybetter_p0c6.websocket.asyncio.wait_for", _fake_wait_for
    )

    api = _FakeApi()
    coordinator = DayBetterDataUpdateCoordinator(
        hass=HomeAssistant(),
        config_entry=ConfigEntry(),
        api=api,  # type: ignore[arg-type]
        session=_ImmediateCloseSession(),  # type: ignore[arg-type]
        user_group=1000001,
    )
    await coordinator.ws_client._async_ws_loop()
    assert attempts == 3
    assert recorded_sleeps == [1.0, 2.0, 4.0]

    # async_stop must NOT raise even if _ws_task previously crashed with an exception
    async def _boom() -> None:
        raise RuntimeError("background failure")

    coordinator.ws_client._ws_task = asyncio.create_task(_boom())
    await asyncio.sleep(0)
    await coordinator.ws_client.async_stop()
    assert coordinator.ws_client._ws_task is None


async def test_category_with_colon_delimiter_resolves_via_flat_meta() -> None:
    coordinator, _, ws = await _make_coordinator()
    await asyncio.sleep(0)
    ws.sent_json.clear()

    coordinator.effects_by_pid["P0C6"] = EffectCatalog.from_categories(
        {"Moods: Night": {"Calm": "A0090428F0F8"}}
    )
    await coordinator.async_set_effect(100002, "Moods: Night: Calm")
    assert coordinator.data[100002].effect == "Moods: Night: Calm"
    assert coordinator.data[100002].effect_category == "Moods: Night"


async def test_stale_poll_does_not_clobber_live_state_and_unchanged_dump_skips_notify() -> (
    None
):
    coordinator, api, ws = await _make_coordinator()
    await asyncio.sleep(0)
    ws.sent_json.clear()

    gate = asyncio.Event()
    started = asyncio.Event()

    async def _slow_get_devices(group_id: int) -> list[DayBetterDevice]:
        started.set()
        await gate.wait()
        return [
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

    api.async_get_devices = _slow_get_devices  # type: ignore[method-assign]
    poll_task = asyncio.create_task(coordinator._async_update_data())
    await started.wait()

    # Live command and WS online pulse arrive while poll is in flight
    await coordinator.async_set_power(100002, True)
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
    gate.set()
    refreshed = await poll_task
    assert refreshed[100002].is_on is True
    assert refreshed[100002].online is True

    # Sending identical A110 status dump twice notifies listeners only on the first change
    status_dump = (
        "A1106C01C8006432320000"
        + "FF0FE764" * 20
        + "01000001010002140058010000020000014852"
    )
    frame = json.dumps(
        {
            "code": "1",
            "data": {
                "desired": {"data": status_dump, "type": 2},
                "deviceName": "DEVTOPIC0002",
            },
        }
    )
    before = coordinator.listener_notified_count
    coordinator.handle_ws_message(frame)
    after_first = coordinator.listener_notified_count
    assert after_first == before + 1
    coordinator.handle_ws_message(frame)
    assert coordinator.listener_notified_count == after_first

    # Out-of-range RGB raises HomeAssistantError (not raw ValueError)
    with pytest.raises(HomeAssistantError, match="Invalid RGB color"):
        await coordinator.async_set_rgb(100002, (300, 0, 0))

    # Local category update succeeds even if device lacks WS topic
    coordinator.data[100002].topic = ""
    await coordinator.async_set_effect_category(100002, "Moods")
    assert coordinator.data[100002].effect_category == "Moods"


async def test_ws_stop_closes_socket_on_unsubscribe_timeout_and_legacy_aiohttp_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "custom_components.daybetter_p0c6.websocket.WS_SHUTDOWN_TIMEOUT", 0.04
    )
    coordinator, _, _ = await _make_coordinator()
    await asyncio.sleep(0)

    class _HangingUnsubWs(_FakeWebSocket):
        async def send_json(self, data: dict[str, Any]) -> None:
            await asyncio.sleep(5)

    ws = _HangingUnsubWs()
    coordinator.ws_client._ws = ws  # type: ignore[assignment]
    coordinator.ws_client._subscribed_topics = {"DEVTOPIC0002"}
    await coordinator.ws_client.async_stop()
    assert ws.closed is True

    # Simulate aiohttp < 3.11 without ClientWSTimeout
    monkeypatch.delattr(aiohttp, "ClientWSTimeout", raising=False)
    captured_kwargs: list[dict[str, Any]] = []

    class _LegacySession:
        def ws_connect(self, url: str, **kwargs: Any) -> Any:
            captured_kwargs.append(kwargs)
            coordinator.ws_client._stop_event.set()
            return _FakeWebSocket(messages=[])

    coordinator.ws_client._session = _LegacySession()  # type: ignore[assignment]
    coordinator.ws_client._stop_event.clear()
    await coordinator.ws_client._async_ws_loop()
    assert captured_kwargs and "receive_timeout" in captured_kwargs[0]
    assert "timeout" not in captured_kwargs[0]


async def test_status_dump_marks_device_online_and_concurrent_stop_safe() -> None:
    coordinator, _, ws = await _make_coordinator()
    await asyncio.sleep(0)
    assert coordinator.data[100002].online is False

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
    assert coordinator.data[100002].online is True

    # Errored topic sync task must not crash async_stop_websocket, and concurrent stops serialize cleanly
    async def _bad_sync() -> None:
        raise RuntimeError("sync boom")

    bad_task = asyncio.create_task(_bad_sync())
    coordinator._topic_sync_tasks.add(bad_task)
    await asyncio.sleep(0)
    await asyncio.gather(
        coordinator.async_stop_websocket(),
        coordinator.async_stop_websocket(),
    )
    assert ws.closed is True

    # If stop_event is set during ws_connect handshake, loop exits without subscribing
    class _StopDuringConnectSession:
        def ws_connect(self, url: str, **kwargs: Any) -> Any:
            coordinator.ws_client._stop_event.set()
            return _FakeWebSocket(messages=[])

    ws_after = _FakeWebSocket()
    coordinator.ws_client._session = _StopDuringConnectSession()  # type: ignore[assignment]
    coordinator.ws_client._stop_event.clear()
    await coordinator.ws_client._async_ws_loop()
    assert ws_after.sent_json == []
    assert coordinator.ws_client.subscribed_topics == frozenset()


async def test_ws_invalid_token_triggers_reauth_without_connecting() -> None:
    called = False

    class _NeverConnectSession:
        def ws_connect(self, url: str, **kwargs: Any) -> Any:
            nonlocal called
            called = True
            return _FakeWebSocket()

    api = _FakeApi()
    api.token = "corrupted\ntoken"
    entry = ConfigEntry()
    coordinator = DayBetterDataUpdateCoordinator(
        hass=HomeAssistant(),
        config_entry=entry,
        api=api,  # type: ignore[arg-type]
        session=_NeverConnectSession(),  # type: ignore[arg-type]
        user_group=1000001,
    )
    await coordinator.ws_client._async_ws_loop()
    assert called is False
    assert entry.reauth_started is True


async def test_noop_topic_sync_skipped_and_brightness_clamped() -> None:
    coordinator, _, _ = await _make_coordinator()
    await asyncio.sleep(0)
    tasks_after_first = len(coordinator.hass.tasks)

    # Subsequent poll with identical topics must NOT spawn a redundant topic-sync task
    await coordinator._async_update_data()
    assert len(coordinator.hass.tasks) == tasks_after_first

    await coordinator.async_set_rgb(100002, (255, 0, 0), brightness=400)
    assert coordinator.data[100002].brightness == 255

    await coordinator.async_set_rgb(100002, (255, 0, 0), brightness=-20)
    assert coordinator.data[100002].brightness == 0
