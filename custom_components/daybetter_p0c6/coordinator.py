from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    EMPTY_EFFECT_CATALOG,
    DayBetterApiClient,
    DayBetterAuthError,
    DayBetterDevice,
    DayBetterError,
    EffectCatalog,
    is_placeholder_mac,
    normalize_mac,
)
from .const import (
    CMD_POWER_OFF,
    CMD_POWER_ON,
    DOMAIN,
    EMPTY_CATALOG_RETRY_SECONDS,
    MAX_RAW_HEX_BYTES,
    SCAN_INTERVAL,
)
from .protocol import (
    build_rgb_command,
    decode_status_dump,
    ensure_crc16,
    is_speed_template,
    scale_rgb,
    validate_raw_hex,
)
from .websocket import DayBetterWebSocketClient

_LOGGER = logging.getLogger(__name__)


def build_device_connections(device: DayBetterDevice) -> set[tuple[str, str]]:
    """Build normalized Device Registry connections for a DayBetter device."""
    connections: set[tuple[str, str]] = set()
    if wlan_mac := normalize_mac(device.wlan_mac):
        connections.add((dr.CONNECTION_NETWORK_MAC, wlan_mac))
    if bt_mac := normalize_mac(device.mac):
        connections.add((dr.CONNECTION_BLUETOOTH, bt_mac))
    return connections


def normalize_registry_connections(
    connections: set[tuple[str, str]],
) -> set[tuple[str, str]]:
    """Canonicalize Bluetooth MAC connections and drop placeholder Bluetooth MACs.

    Home Assistant's Device Registry normalizes CONNECTION_NETWORK_MAC via
    format_mac(), but stores CONNECTION_BLUETOOTH verbatim and case-sensitively.
    Earlier versions stored raw lowercase Bluetooth MACs from the API, which
    later merged alongside uppercase MACs and produced duplicate Bluetooth
    entries on the device card.
    """
    cleaned: set[tuple[str, str]] = set()
    for conn_type, conn_value in connections:
        if conn_type == dr.CONNECTION_BLUETOOTH:
            if normalized := normalize_mac(conn_value):
                cleaned.add((dr.CONNECTION_BLUETOOTH, normalized))
            elif not is_placeholder_mac(conn_value):
                cleaned.add((conn_type, conn_value))
        else:
            cleaned.add((conn_type, conn_value))
    return cleaned


class DayBetterDataUpdateCoordinator(DataUpdateCoordinator[dict[int, DayBetterDevice]]):
    """Coordinator managing DayBetter REST polling and real-time WebSocket push."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        api: DayBetterApiClient,
        session: aiohttp.ClientSession,
        user_group: int,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=SCAN_INTERVAL,
        )
        self.api = api
        self.user_group = user_group
        self.effects_by_pid: dict[str, EffectCatalog] = {}
        self._catalog_retry_after: dict[str, float] = {}
        self._topic_to_device_id: dict[str, int] = {}
        self._last_realtime_update: dict[int, float] = {}
        self._topic_sync_tasks: set[asyncio.Task[None]] = set()
        self.ws_client = DayBetterWebSocketClient(
            hass=hass,
            session=session,
            get_token=lambda: self.api.token,
            get_topics=lambda: set(self._topic_to_device_id),
            on_message=self.handle_ws_message,
            on_auth_error=lambda: self.config_entry.async_start_reauth(self.hass),
        )

    async def _async_update_data(self) -> dict[int, DayBetterDevice]:
        poll_started_at = time.monotonic()
        try:
            devices = await self.api.async_get_devices(self.user_group)
        except DayBetterAuthError as err:
            raise ConfigEntryAuthFailed(
                f"DayBetter authentication failed: {err}"
            ) from err
        except DayBetterError as err:
            raise UpdateFailed(
                f"Error communicating with DayBetter API: {err}"
            ) from err

        now = time.monotonic()
        missing_pids = sorted(
            {
                device.mold_pid
                for device in devices
                if device.mold_pid not in self.effects_by_pid
                and now >= self._catalog_retry_after.get(device.mold_pid, 0.0)
            }
        )
        if missing_pids:
            try:
                catalogs = await asyncio.gather(
                    *(self.api.async_get_effect_catalog(pid) for pid in missing_pids)
                )
            except DayBetterAuthError as err:
                raise ConfigEntryAuthFailed(
                    f"DayBetter authentication failed loading effects: {err}"
                ) from err
            retry_deadline = time.monotonic() + EMPTY_CATALOG_RETRY_SECONDS
            for pid, catalog in zip(missing_pids, catalogs, strict=True):
                if catalog.flat:
                    self.effects_by_pid[pid] = catalog
                    self._catalog_retry_after.pop(pid, None)
                else:
                    self._catalog_retry_after[pid] = retry_deadline

        # Merge synchronously after all awaits so concurrent WS updates and in-flight
        # commands are never overwritten or redirected to detached device instances.
        previous = self.data or {}
        result: dict[int, DayBetterDevice] = {}
        topic_to_device_id: dict[str, int] = {}

        for fetched in devices:
            if old := previous.get(fetched.device_id):
                metadata_changed = (
                    old.name != fetched.name
                    or old.mac != fetched.mac
                    or old.wlan_mac != fetched.wlan_mac
                    or old.mold_pid != fetched.mold_pid
                )
                old.topic = fetched.topic
                old.name = fetched.name
                old.mac = fetched.mac
                old.wlan_mac = fetched.wlan_mac
                old.mold_pid = fetched.mold_pid
                if (
                    self._last_realtime_update.get(fetched.device_id, 0.0)
                    < poll_started_at
                ):
                    old.online = fetched.online
                    old.is_on = fetched.is_on
                if metadata_changed:
                    self._async_sync_device_registry(old)
                device = old
            else:
                device = fetched

            catalog = self.get_effect_catalog(device.mold_pid)
            if device.effect_category is None and catalog.categories:
                device.effect_category = catalog.categories[0]

            result[device.device_id] = device
            if device.topic:
                topic_to_device_id[device.topic] = device.device_id

        # Prune realtime timestamps for devices removed from the account.
        for stale_id in list(self._last_realtime_update):
            if stale_id not in result:
                self._last_realtime_update.pop(stale_id, None)

        self._topic_to_device_id = topic_to_device_id
        if (
            self.ws_client.is_connected
            and frozenset(topic_to_device_id) != self.ws_client.subscribed_topics
        ):
            # Schedule topic sync on the next event-loop tick so self.data already
            # contains newly discovered devices before CMD_QUERY_STATE replies arrive.
            # async_sync_topics() reads live self._get_topics() under _topic_sync_lock.
            task = self.hass.async_create_task(
                self.ws_client.async_sync_topics(),
                name=f"{DOMAIN}_ws_sync_topics",
            )
            self._topic_sync_tasks.add(task)
            task.add_done_callback(self._topic_sync_tasks.discard)

        return result

    def _async_sync_device_registry(self, device: DayBetterDevice) -> None:
        """Propagate updated device name, model, or MAC connections to HA Device Registry."""
        device_registry = dr.async_get(self.hass)
        if device_registry is None:
            return
        dev_entry = device_registry.async_get_device(
            identifiers={(DOMAIN, str(device.device_id))}
        )
        if dev_entry is None:
            return
        connections = build_device_connections(device)
        cleaned = normalize_registry_connections(set(dev_entry.connections))
        update_kwargs: dict[str, Any] = {
            "name": device.name,
            "model": device.mold_pid,
        }
        if cleaned != dev_entry.connections:
            update_kwargs["new_connections"] = cleaned | connections
        elif connections:
            update_kwargs["merge_connections"] = connections
        try:
            device_registry.async_update_device(dev_entry.id, **update_kwargs)
        except (ValueError, HomeAssistantError) as err:
            _LOGGER.warning(
                "Could not update Device Registry connections for device %s: %s",
                device.device_id,
                err,
            )
            device_registry.async_update_device(
                dev_entry.id,
                name=device.name,
                model=device.mold_pid,
            )

    def get_effect_catalog(self, mold_pid: str) -> EffectCatalog:
        """Return cached EffectCatalog for a device PID."""
        return self.effects_by_pid.get(mold_pid, EMPTY_EFFECT_CATALOG)

    def get_effects_for_pid(self, mold_pid: str) -> dict[str, str]:
        """Return cached flat {Category: Name -> HEX_COMMAND} map for a device PID."""
        return self.get_effect_catalog(mold_pid).flat

    def async_start_websocket(self) -> None:
        """Start the resilient background WebSocket listener task."""
        self.ws_client.start()

    async def async_stop_websocket(self) -> None:
        """Cancel pending topic syncs, unsubscribe active topics, and stop the WebSocket task."""
        pending = list(self._topic_sync_tasks)
        self._topic_sync_tasks.clear()
        for sync_task in pending:
            if not sync_task.done():
                sync_task.cancel()
            try:
                await sync_task
            except asyncio.CancelledError:
                pass
            except Exception as err:
                _LOGGER.debug(
                    "Topic sync task exited with error before stop: %s",
                    err,
                )
        await self.ws_client.async_stop()

    async def async_send_ws_command(self, topic: str, hex_command: str) -> None:
        """Send a type-2 hex command frame over the WebSocket."""
        await self.ws_client.async_send_command(topic, hex_command)

    def handle_ws_message(self, raw_message: str) -> None:
        """Parse an inbound WebSocket text message and update coordinator state."""
        text = raw_message.strip()
        if not text or text == "heart":
            return

        try:
            payload = json.loads(text)
        except ValueError:
            _LOGGER.debug("Ignoring non-JSON WebSocket frame: %s", text)
            return

        if not isinstance(payload, dict):
            return

        data = payload.get("data")
        if not isinstance(data, dict):
            return

        topic = data.get("deviceName")
        desired = data.get("desired")
        if not topic or not isinstance(desired, dict):
            return

        device_id = self._topic_to_device_id.get(str(topic))
        if device_id is None or not self.data or device_id not in self.data:
            return

        device = self.data[device_id]
        msg_type = str(desired.get("type", ""))
        msg_data = desired.get("data")

        if msg_type == "4":
            if str(msg_data) == "1":
                self._last_realtime_update[device_id] = time.monotonic()
                if not device.online:
                    device.online = True
                    self.async_update_listeners()
            elif str(msg_data) == "0":
                _LOGGER.debug(
                    "Ignoring transient status '0' pulse for device %s (%s)",
                    device.device_id,
                    topic,
                )
            return

        if msg_type == "2" and msg_data is not None:
            ack = str(msg_data).strip().upper()
            device.last_ack = ack
            _LOGGER.debug(
                "Received WebSocket ACK for device %s (%s): %s",
                device.device_id,
                topic,
                ack,
            )
            if status := decode_status_dump(ack):
                self._last_realtime_update[device_id] = time.monotonic()
                new_speed = (
                    status.effect_speed
                    if status.effect_speed is not None
                    else device.effect_speed
                )
                if (
                    not device.online
                    or device.is_on != status.is_on
                    or device.brightness != status.brightness
                    or device.effect_speed != new_speed
                    or device.rgb_color != status.rgb_color
                ):
                    device.online = True
                    device.is_on = status.is_on
                    device.brightness = status.brightness
                    device.effect_speed = new_speed
                    device.rgb_color = status.rgb_color
                    self.async_update_listeners()

    async def async_set_power(self, device_id: int, is_on: bool) -> None:
        """Set device power state via WebSocket, falling back to REST on failure."""
        device = self._require_device(device_id, require_topic=False)

        sent_via_ws = False
        if device.topic and self.ws_client.is_connected:
            hex_cmd = CMD_POWER_ON if is_on else CMD_POWER_OFF
            try:
                await self.async_send_ws_command(device.topic, hex_cmd)
                sent_via_ws = True
            except HomeAssistantError as err:
                _LOGGER.debug(
                    "WebSocket power command failed for device %s, falling back to REST: %s",
                    device_id,
                    err,
                )

        if not sent_via_ws:
            try:
                await self.api.async_set_power(device_id, is_on)
            except DayBetterAuthError as err:
                self.config_entry.async_start_reauth(self.hass)
                raise HomeAssistantError(f"Authentication error: {err}") from err
            except DayBetterError as err:
                raise HomeAssistantError(f"Failed to set power state: {err}") from err

        if current := (self.data or {}).get(device_id):
            self._last_realtime_update[device_id] = time.monotonic()
            current.is_on = is_on
            self.async_update_listeners()

    async def async_set_rgb(
        self,
        device_id: int,
        rgb_color: tuple[int, int, int],
        brightness: int | None = None,
    ) -> None:
        """Send a solid RGB color frame over WebSocket."""
        device = self._require_device(device_id)
        raw_brightness = (
            brightness
            if brightness is not None
            else (device.brightness if device.brightness is not None else 255)
        )
        effective_brightness = max(0, min(255, int(raw_brightness)))
        scaled = scale_rgb(rgb_color, effective_brightness)
        try:
            hex_cmd = build_rgb_command(*scaled)
        except ValueError as err:
            raise HomeAssistantError(f"Invalid RGB color {rgb_color}: {err}") from err
        await self.async_send_ws_command(device.topic, hex_cmd)
        if current := (self.data or {}).get(device_id):
            self._last_realtime_update[device_id] = time.monotonic()
            current.is_on = True
            current.rgb_color = rgb_color
            current.brightness = effective_brightness
            current.effect = None
            self.async_update_listeners()

    async def async_set_effect(self, device_id: int, effect: str) -> None:
        """Activate a scene or rhythm effect preset over WebSocket."""
        device = self._require_device(device_id)
        catalog = self.get_effect_catalog(device.mold_pid)
        raw_cmd = catalog.flat.get(effect)
        resolved_name = effect
        resolved_category: str | None = None

        if raw_cmd is not None:
            meta = catalog.flat_meta.get(effect)
            if meta is not None:
                resolved_category = meta[0]
        else:
            for category, items in catalog.by_category.items():
                if effect in items:
                    raw_cmd = items[effect]
                    resolved_category = category
                    resolved_name = f"{category}: {effect}"
                    break

        if not raw_cmd:
            raise HomeAssistantError(
                f"Unknown effect '{effect}' for device {device.name}"
            )
        try:
            hex_cmd = ensure_crc16(raw_cmd, speed=device.effect_speed)
        except ValueError as err:
            raise HomeAssistantError(
                f"Effect '{effect}' does not have a valid hex command"
            ) from err
        await self.async_send_ws_command(device.topic, hex_cmd)
        if current := (self.data or {}).get(device_id):
            self._last_realtime_update[device_id] = time.monotonic()
            current.is_on = True
            current.effect = resolved_name
            if resolved_category is not None:
                current.effect_category = resolved_category
            self.async_update_listeners()

    async def async_set_effect_category(self, device_id: int, category: str) -> None:
        """Select the active effect category for filtering the effect select entity."""
        device = self._require_device(device_id, require_topic=False)
        catalog = self.get_effect_catalog(device.mold_pid)
        if category not in catalog.by_category:
            raise HomeAssistantError(
                f"Unknown effect category '{category}' for device {device.name}"
            )
        device.effect_category = category
        self.async_update_listeners()

    async def async_set_category_effect(self, device_id: int, scene_name: str) -> None:
        """Activate a scene by name within the device's selected category."""
        device = self._require_device(device_id)
        catalog = self.get_effect_catalog(device.mold_pid)
        category = device.effect_category or (
            catalog.categories[0] if catalog.categories else None
        )
        if category and scene_name in catalog.by_category.get(category, {}):
            await self.async_set_effect(device_id, f"{category}: {scene_name}")
            return
        await self.async_set_effect(device_id, scene_name)

    async def async_set_effect_speed(self, device_id: int, speed: int) -> None:
        """Set animation speed (1-100%) and re-apply if a template effect is active while on."""
        device = self._require_device(device_id, require_topic=False)
        clamped = max(1, min(100, int(speed)))

        if device.is_on and device.effect:
            raw_cmd = self.get_effects_for_pid(device.mold_pid).get(device.effect)
            if raw_cmd and is_speed_template(raw_cmd):
                if not device.topic:
                    raise HomeAssistantError(
                        f"Device {device.name} is missing a WebSocket topic"
                    )
                try:
                    hex_cmd = ensure_crc16(raw_cmd, speed=clamped)
                except ValueError as err:
                    raise HomeAssistantError(
                        f"Effect '{device.effect}' does not have a valid hex command"
                    ) from err
                await self.async_send_ws_command(device.topic, hex_cmd)

        if current := (self.data or {}).get(device_id):
            current.effect_speed = clamped
            self.async_update_listeners()

    async def async_send_raw_command(self, device_id: int, hex_data: str) -> None:
        """Validate and send an arbitrary raw hex command over WebSocket."""
        device = self._require_device(device_id)
        try:
            cleaned = validate_raw_hex(hex_data, max_bytes=MAX_RAW_HEX_BYTES)
        except ValueError as err:
            raise HomeAssistantError(f"Invalid hex payload: {err}") from err
        await self.async_send_ws_command(device.topic, cleaned)

    def _require_device(
        self, device_id: int, *, require_topic: bool = True
    ) -> DayBetterDevice:
        if not self.data or device_id not in self.data:
            raise HomeAssistantError(f"Unknown DayBetter device ID: {device_id}")
        device = self.data[device_id]
        if require_topic and not device.topic:
            raise HomeAssistantError(
                f"Device {device.name} is missing a WebSocket topic"
            )
        return device
