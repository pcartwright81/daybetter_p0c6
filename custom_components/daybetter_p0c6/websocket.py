from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import AsyncExitStack, suppress
import logging
import random
import re
import time
from typing import Any
from urllib.parse import quote

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .api import is_valid_token
from .const import (
    APP_VERSION,
    CMD_QUERY_STATE,
    DOMAIN,
    LANGUAGE_TYPE,
    SYSTEM_MODEL,
    USER_AGENT,
    WS_CONNECT_TIMEOUT,
    WS_HEALTHY_CONNECTION_SECONDS,
    WS_HEARTBEAT_INTERVAL,
    WS_RECEIVE_TIMEOUT,
    WS_RECONNECT_MAX_DELAY,
    WS_RECONNECT_MIN_DELAY,
    WS_SEND_TIMEOUT,
    WS_SHUTDOWN_TIMEOUT,
    WS_URL_TEMPLATE,
)

_LOGGER = logging.getLogger(__name__)

_WS_TOKEN_PATH_RE = re.compile(r"(/iot/)[^\s'\"/?#]+", re.IGNORECASE)


def _epoch_ms() -> int:
    return int(time.time() * 1000)


def redact_token(text: str, *tokens: str | None) -> str:
    """Replace sensitive token variants and WebSocket /iot/<token> paths in text."""
    redacted = _WS_TOKEN_PATH_RE.sub(r"\1[REDACTED]", text)
    for token in tokens:
        if token:
            redacted = redacted.replace(token, "[REDACTED]")
    return redacted


class DayBetterWebSocketClient:
    """Resilient WebSocket client for DayBetter cloud push and commands."""

    def __init__(
        self,
        hass: HomeAssistant,
        session: aiohttp.ClientSession,
        get_token: Callable[[], str | None],
        get_topics: Callable[[], set[str]],
        on_message: Callable[[str], None],
        on_auth_error: Callable[[], None],
    ) -> None:
        self._hass = hass
        self._session = session
        self._get_token = get_token
        self._get_topics = get_topics
        self._on_message = on_message
        self._on_auth_error = on_auth_error
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._ws_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._stop_lock = asyncio.Lock()
        self._ws_send_lock = asyncio.Lock()
        self._topic_sync_lock = asyncio.Lock()
        self._subscribed_topics: set[str] = set()
        self._disconnect_logged = False

    def _redact_error(
        self,
        err: BaseException,
        token: str | None = None,
        encoded_token: str | None = None,
    ) -> str:
        active_token = token if token is not None else self._get_token()
        active_encoded = (
            encoded_token
            if encoded_token is not None
            else (quote(active_token, safe="") if active_token else None)
        )
        detail = redact_token(str(err), active_token, active_encoded).strip()
        return detail or type(err).__name__

    @property
    def is_connected(self) -> bool:
        """Return True when the WebSocket is open."""
        return self._ws is not None and not self._ws.closed

    @property
    def subscribed_topics(self) -> frozenset[str]:
        """Return currently subscribed device topics."""
        return frozenset(self._subscribed_topics)

    def start(self) -> None:
        """Start the background WebSocket listener task."""
        if self._ws_task is not None and not self._ws_task.done():
            return
        self._stop_event.clear()
        self._ws_task = self._hass.async_create_background_task(
            self._async_ws_loop(),
            name=f"{DOMAIN}_websocket",
        )

    async def async_stop(self) -> None:
        """Unsubscribe active topics, close the socket with a timeout, and stop the task."""
        async with self._stop_lock:
            self._stop_event.set()
            ws = self._ws
            if ws is not None and not ws.closed:
                try:
                    async with asyncio.timeout(WS_SHUTDOWN_TIMEOUT / 2):
                        async with self._topic_sync_lock:
                            for topic in list(self._subscribed_topics):
                                with suppress(HomeAssistantError):
                                    await self._async_unsubscribe_topic(topic)
                except (
                    TimeoutError,
                    aiohttp.ClientError,
                    OSError,
                    RuntimeError,
                ) as err:
                    _LOGGER.debug(
                        "Error unsubscribing topics during DayBetter WebSocket shutdown: %s",
                        self._redact_error(err),
                    )
                finally:
                    try:
                        async with asyncio.timeout(WS_SHUTDOWN_TIMEOUT / 2):
                            await ws.close()
                    except (
                        TimeoutError,
                        aiohttp.ClientError,
                        OSError,
                        RuntimeError,
                    ) as err:
                        _LOGGER.debug(
                            "Error closing DayBetter WebSocket during shutdown: %s",
                            self._redact_error(err),
                        )
            self._subscribed_topics.clear()

            task = self._ws_task
            self._ws_task = None
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception as err:
                    _LOGGER.debug(
                        "DayBetter WebSocket task exited with error before stop: %s",
                        self._redact_error(err),
                    )
            self._ws = None

    async def _async_ws_loop(self) -> None:
        backoff = float(WS_RECONNECT_MIN_DELAY)
        while not self._stop_event.is_set():
            token = self._get_token()
            if not token:
                self._log_disconnect("WebSocket waiting for authentication token")
                with suppress(TimeoutError):
                    await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                backoff = min(backoff * 2, float(WS_RECONNECT_MAX_DELAY))
                continue
            if not is_valid_token(token):
                _LOGGER.warning(
                    "DayBetter WebSocket token is invalid; triggering reauth"
                )
                self._on_auth_error()
                return

            encoded_token = quote(token, safe="")
            url = WS_URL_TEMPLATE.format(token=encoded_token)
            headers = {
                "appVersion": APP_VERSION,
                "languageType": LANGUAGE_TYPE,
                "systemModel": SYSTEM_MODEL,
                "User-Agent": USER_AGENT,
            }
            ws_kwargs: dict[str, Any] = {
                "headers": headers,
                "autoping": True,
                "heartbeat": WS_HEARTBEAT_INTERVAL,
            }
            if hasattr(aiohttp, "ClientWSTimeout"):
                ws_kwargs["timeout"] = aiohttp.ClientWSTimeout(
                    ws_receive=WS_RECEIVE_TIMEOUT,
                    ws_close=WS_SHUTDOWN_TIMEOUT,
                )
            else:
                ws_kwargs["receive_timeout"] = WS_RECEIVE_TIMEOUT

            heartbeat_task: asyncio.Task[None] | None = None
            connected_at: float | None = None
            try:
                async with AsyncExitStack() as stack:
                    async with asyncio.timeout(WS_CONNECT_TIMEOUT):
                        ws = await stack.enter_async_context(
                            self._session.ws_connect(url, **ws_kwargs)
                        )
                    if self._stop_event.is_set():
                        break
                    connected_at = time.monotonic()
                    self._ws = ws
                    self._subscribed_topics.clear()
                    if self._disconnect_logged:
                        _LOGGER.info("Reconnected to DayBetter WebSocket")
                        self._disconnect_logged = False
                    else:
                        _LOGGER.debug("Connected to DayBetter WebSocket")

                    await self.async_sync_topics()
                    heartbeat_task = asyncio.create_task(
                        self._async_heartbeat_loop(ws),
                        name=f"{DOMAIN}_ws_heartbeat",
                    )

                    async for msg in ws:
                        if self._stop_event.is_set():
                            break
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            try:
                                self._on_message(msg.data)
                            except Exception:
                                _LOGGER.exception(
                                    "Unhandled error processing DayBetter WebSocket message"
                                )
                        elif msg.type in (
                            aiohttp.WSMsgType.CLOSED,
                            aiohttp.WSMsgType.CLOSE,
                            aiohttp.WSMsgType.ERROR,
                        ):
                            _LOGGER.debug("DayBetter WebSocket closed: %s", msg.type)
                            break
            except asyncio.CancelledError:
                raise
            except aiohttp.WSServerHandshakeError as err:
                safe_err = self._redact_error(err, token, encoded_token)
                if err.status in (401, 403):
                    _LOGGER.warning(
                        "DayBetter WebSocket authentication failed (HTTP %s); triggering reauth",
                        err.status,
                    )
                    self._on_auth_error()
                    return
                self._log_disconnect(
                    f"WebSocket handshake failed (HTTP {err.status}): {safe_err}"
                )
            except Exception as err:
                safe_err = self._redact_error(err, token, encoded_token)
                self._log_disconnect(f"WebSocket error: {safe_err}")
            finally:
                if heartbeat_task is not None:
                    heartbeat_task.cancel()
                    with suppress(
                        asyncio.CancelledError,
                        aiohttp.ClientError,
                        OSError,
                        RuntimeError,
                    ):
                        await heartbeat_task
                if (
                    connected_at is not None
                    and time.monotonic() - connected_at >= WS_HEALTHY_CONNECTION_SECONDS
                ):
                    backoff = float(WS_RECONNECT_MIN_DELAY)
                self._ws = None
                self._subscribed_topics.clear()

            if self._stop_event.is_set():
                break

            delay = backoff * random.uniform(0.8, 1.2)
            with suppress(TimeoutError):
                await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
            backoff = min(backoff * 2, float(WS_RECONNECT_MAX_DELAY))

    def _log_disconnect(self, detail: str) -> None:
        if not self._disconnect_logged:
            _LOGGER.warning("DayBetter %s; will retry in background", detail)
            self._disconnect_logged = True
        else:
            _LOGGER.debug("DayBetter %s", detail)

    async def _async_heartbeat_loop(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        while not self._stop_event.is_set() and not ws.closed:
            await asyncio.sleep(WS_HEARTBEAT_INTERVAL)
            if ws.closed or self._stop_event.is_set():
                break
            try:
                async with self._ws_send_lock:
                    if ws.closed:
                        break
                    async with asyncio.timeout(WS_SEND_TIMEOUT):
                        await ws.send_str("heart")
            except (TimeoutError, aiohttp.ClientError, OSError, RuntimeError) as err:
                _LOGGER.debug(
                    "DayBetter WebSocket heartbeat failed: %s",
                    self._redact_error(err),
                )
                with suppress(Exception):
                    async with asyncio.timeout(WS_SHUTDOWN_TIMEOUT):
                        await ws.close()
                break

    async def async_sync_topics(self, active_topics: set[str] | None = None) -> None:
        """Subscribe to newly active topics and unsubscribe removed topics."""
        async with self._topic_sync_lock:
            if not self.is_connected:
                return

            desired = active_topics if active_topics is not None else self._get_topics()
            removed = self._subscribed_topics - desired
            for topic in list(removed):
                try:
                    await self._async_unsubscribe_topic(topic)
                except HomeAssistantError as err:
                    _LOGGER.warning("Failed to unsubscribe topic %s: %s", topic, err)

            added = desired - self._subscribed_topics
            for topic in sorted(added):
                try:
                    await self._async_subscribe_topic(topic)
                except HomeAssistantError as err:
                    _LOGGER.warning("Failed to subscribe to topic %s: %s", topic, err)

    async def _async_subscribe_topic(self, topic: str) -> None:
        """Subscribe to a device topic and query its initial state (caller holds _topic_sync_lock)."""
        if topic in self._subscribed_topics:
            return
        self._subscribed_topics.add(topic)
        try:
            await self.async_send_json(
                {
                    "data": "",
                    "topic": topic,
                    "time": _epoch_ms(),
                    "type": 0,
                    "classify": 0,
                }
            )
            await self.async_send_command(topic, CMD_QUERY_STATE)
        except HomeAssistantError:
            self._subscribed_topics.discard(topic)
            raise

    async def _async_unsubscribe_topic(self, topic: str) -> None:
        """Unsubscribe from a device topic (caller holds _topic_sync_lock)."""
        try:
            await self.async_send_json(
                {
                    "data": "",
                    "topic": topic,
                    "time": _epoch_ms(),
                    "type": 1,
                    "classify": 0,
                }
            )
        finally:
            self._subscribed_topics.discard(topic)

    async def async_send_json(self, payload: dict[str, Any]) -> None:
        """Send a JSON frame while holding the send lock and validating socket state."""
        ws_to_close: aiohttp.ClientWebSocketResponse | None = None
        send_error: tuple[str, BaseException] | None = None
        async with self._ws_send_lock:
            ws = self._ws
            if ws is None or ws.closed:
                raise HomeAssistantError("DayBetter WebSocket is not connected")
            try:
                async with asyncio.timeout(WS_SEND_TIMEOUT):
                    await ws.send_json(payload)
            except (TimeoutError, aiohttp.ClientError, OSError, RuntimeError) as err:
                ws_to_close = ws
                send_error = (self._redact_error(err), err)

        if send_error is not None:
            if ws_to_close is not None and not ws_to_close.closed:
                with suppress(Exception):
                    async with asyncio.timeout(WS_SHUTDOWN_TIMEOUT):
                        await ws_to_close.close()
            safe_err, original = send_error
            raise HomeAssistantError(
                f"Failed to send DayBetter WebSocket frame: {safe_err}"
            ) from original

    async def async_send_command(self, topic: str, hex_command: str) -> None:
        """Send a type-2 hex command frame over the WebSocket."""
        cleaned = hex_command.strip().upper()
        _LOGGER.debug("Sending WebSocket command to %s: %s", topic, cleaned)
        await self.async_send_json(
            {
                "data": cleaned,
                "topic": topic,
                "groupId": "",
                "time": _epoch_ms(),
                "type": 2,
                "classify": 0,
            }
        )
