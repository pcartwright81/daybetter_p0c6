from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
import sys
import types
from typing import Any, Generic, TypeVar

_T = TypeVar("_T")


def _install_ha_stubs() -> None:
    if "homeassistant" in sys.modules:
        return
    try:
        __import__("homeassistant")
        return
    except ImportError:
        pass

    ha = types.ModuleType("homeassistant")
    sys.modules["homeassistant"] = ha

    const = types.ModuleType("homeassistant.const")
    const.ATTR_ENTITY_ID = "entity_id"
    const.EVENT_HOMEASSISTANT_STOP = "homeassistant_stop"
    const.PERCENTAGE = "%"

    class Platform(StrEnum):
        LIGHT = "light"
        SELECT = "select"
        NUMBER = "number"

    const.Platform = Platform
    sys.modules["homeassistant.const"] = const

    exceptions = types.ModuleType("homeassistant.exceptions")

    class HomeAssistantError(Exception):
        pass

    class ConfigEntryAuthFailed(HomeAssistantError):
        pass

    exceptions.HomeAssistantError = HomeAssistantError
    exceptions.ConfigEntryAuthFailed = ConfigEntryAuthFailed
    sys.modules["homeassistant.exceptions"] = exceptions

    core = types.ModuleType("homeassistant.core")

    class Event:
        pass

    class ServiceCall:
        def __init__(self, data: dict[str, Any]) -> None:
            self.data = data

    class _FakeBus:
        def __init__(self) -> None:
            self.listeners: list[tuple[str, Any]] = []

        def async_listen_once(
            self, event_type: str, listener: Any
        ) -> Callable[[], None]:
            self.listeners.append((event_type, listener))
            return lambda: None

    class _FakeServices:
        def __init__(self) -> None:
            self._handlers: dict[tuple[str, str], Any] = {}
            self._schemas: dict[tuple[str, str], Any] = {}

        def has_service(self, domain: str, service: str) -> bool:
            return (domain, service) in self._handlers

        def async_register(
            self,
            domain: str,
            service: str,
            handler: Any,
            schema: Any = None,
        ) -> None:
            self._handlers[(domain, service)] = handler
            self._schemas[(domain, service)] = schema

        def async_remove(self, domain: str, service: str) -> None:
            self._handlers.pop((domain, service), None)
            self._schemas.pop((domain, service), None)

        async def async_call(
            self, domain: str, service: str, service_data: dict[str, Any]
        ) -> None:
            key = (domain, service)
            schema = self._schemas.get(key)
            data = schema(service_data) if schema is not None else service_data
            await self._handlers[key](ServiceCall(data))

    class _FakeConfigEntries:
        def __init__(self) -> None:
            self._entries: dict[str, Any] = {}
            self.forwarded: list[tuple[str, list[Any]]] = []
            self.unload_result = True

        def add_entry(self, entry: Any) -> None:
            self._entries[entry.entry_id] = entry

        def async_get_entry(self, entry_id: str) -> Any:
            return self._entries.get(entry_id)

        def async_entries(self, domain: str | None = None) -> list[Any]:
            return list(self._entries.values())

        async def async_forward_entry_setups(
            self, entry: Any, platforms: list[Any]
        ) -> None:
            self.forwarded.append((entry.entry_id, list(platforms)))

        async def async_unload_platforms(
            self, entry: Any, platforms: list[Any]
        ) -> bool:
            return self.unload_result

    class HomeAssistant:
        def __init__(self) -> None:
            self.bus = _FakeBus()
            self.services = _FakeServices()
            self.config_entries = _FakeConfigEntries()
            self.tasks: list[asyncio.Task[Any]] = []

        def async_create_background_task(
            self, target: Any, name: str | None = None
        ) -> asyncio.Task[Any]:
            task = asyncio.create_task(target, name=name)
            self.tasks.append(task)
            return task

        def async_create_task(
            self, target: Any, name: str | None = None
        ) -> asyncio.Task[Any]:
            task = asyncio.create_task(target, name=name)
            self.tasks.append(task)
            return task

    def callback(func: _T) -> _T:
        return func

    core.Event = Event
    core.ServiceCall = ServiceCall
    core.HomeAssistant = HomeAssistant
    core.callback = callback
    sys.modules["homeassistant.core"] = core

    config_entries = types.ModuleType("homeassistant.config_entries")

    class ConfigEntryState(StrEnum):
        NOT_LOADED = "not_loaded"
        LOADED = "loaded"
        SETUP_ERROR = "setup_error"
        SETUP_RETRY = "setup_retry"

    class ConfigEntry(Generic[_T]):
        def __init__(
            self,
            data: dict[str, Any] | None = None,
            *,
            entry_id: str = "entry_1",
            unique_id: str | None = None,
            state: ConfigEntryState = ConfigEntryState.LOADED,
        ) -> None:
            self.data = data or {}
            self.entry_id = entry_id
            self.unique_id = unique_id
            self.state = state
            self._runtime_data_set = False
            self._runtime_data: Any = None
            self.reauth_started = False
            self.on_unload_callbacks: list[Any] = []

        @property
        def runtime_data(self) -> Any:
            if not self._runtime_data_set:
                raise AttributeError("runtime_data is not set")
            return self._runtime_data

        @runtime_data.setter
        def runtime_data(self, value: Any) -> None:
            self._runtime_data = value
            self._runtime_data_set = True

        def async_start_reauth(self, hass: Any) -> None:
            self.reauth_started = True

        def async_on_unload(self, func: Any) -> None:
            self.on_unload_callbacks.append(func)

    class _AbortFlow(Exception):
        def __init__(self, reason: str) -> None:
            super().__init__(reason)
            self.reason = reason

    class ConfigFlow:
        def __init_subclass__(cls, **kwargs: Any) -> None:
            super().__init_subclass__()

        hass: Any = None
        _unique_id: str | None = None
        _configured_unique_ids: set[str] | None = None
        _stub_reauth_entry: Any = None

        async def async_set_unique_id(self, unique_id: str | None) -> None:
            self._unique_id = unique_id

        def _get_reauth_entry(self) -> Any:
            return self._stub_reauth_entry

        def _abort_if_unique_id_configured(self) -> None:
            configured = self._configured_unique_ids or set()
            if self._unique_id is not None and self._unique_id in configured:
                raise _AbortFlow("already_configured")

        def _abort_if_unique_id_mismatch(
            self, *, reason: str = "wrong_account"
        ) -> None:
            entry = self._stub_reauth_entry
            if entry is not None and entry.unique_id != self._unique_id:
                raise _AbortFlow(reason)

        def async_show_menu(
            self, *, step_id: str, menu_options: list[str]
        ) -> dict[str, Any]:
            return {"type": "menu", "step_id": step_id, "menu_options": menu_options}

        def async_show_form(
            self,
            *,
            step_id: str,
            data_schema: Any = None,
            errors: dict[str, str] | None = None,
            description_placeholders: dict[str, str] | None = None,
        ) -> dict[str, Any]:
            return {
                "type": "form",
                "step_id": step_id,
                "data_schema": data_schema,
                "errors": errors or {},
                "description_placeholders": description_placeholders or {},
            }

        def async_create_entry(
            self, *, title: str, data: dict[str, Any]
        ) -> dict[str, Any]:
            return {"type": "create_entry", "title": title, "data": data}

        def async_update_reload_and_abort(
            self, entry: Any, *, data_updates: dict[str, Any]
        ) -> dict[str, Any]:
            entry.data = {**entry.data, **data_updates}
            return {"type": "abort", "reason": "reauth_successful", "entry": entry}

    config_entries.AbortFlow = _AbortFlow
    config_entries.ConfigEntry = ConfigEntry
    config_entries.ConfigEntryState = ConfigEntryState
    config_entries.ConfigFlow = ConfigFlow
    config_entries.ConfigFlowResult = dict[str, Any]
    sys.modules["homeassistant.config_entries"] = config_entries

    helpers = types.ModuleType("homeassistant.helpers")
    sys.modules["homeassistant.helpers"] = helpers

    typing_mod = types.ModuleType("homeassistant.helpers.typing")
    typing_mod.ConfigType = dict[str, Any]
    sys.modules["homeassistant.helpers.typing"] = typing_mod

    selector_mod = types.ModuleType("homeassistant.helpers.selector")

    class TextSelectorType(StrEnum):
        TEXT = "text"
        PASSWORD = "password"
        EMAIL = "email"

    @dataclass
    class TextSelectorConfig:
        type: TextSelectorType = TextSelectorType.TEXT

    class TextSelector:
        def __init__(self, config: TextSelectorConfig | None = None) -> None:
            self.config = config or TextSelectorConfig()

        def __call__(self, value: Any) -> str:
            return str(value)

    selector_mod.TextSelector = TextSelector
    selector_mod.TextSelectorConfig = TextSelectorConfig
    selector_mod.TextSelectorType = TextSelectorType
    sys.modules["homeassistant.helpers.selector"] = selector_mod

    aiohttp_client = types.ModuleType("homeassistant.helpers.aiohttp_client")
    aiohttp_client.async_get_clientsession = lambda hass: None
    sys.modules["homeassistant.helpers.aiohttp_client"] = aiohttp_client

    cv = types.ModuleType("homeassistant.helpers.config_validation")
    cv.entity_ids = lambda value: [value] if isinstance(value, str) else list(value)
    cv.string = str
    cv.config_entry_only_config_schema = lambda domain: lambda config: config
    sys.modules["homeassistant.helpers.config_validation"] = cv

    er = types.ModuleType("homeassistant.helpers.entity_registry")
    er.async_get = lambda hass: None
    sys.modules["homeassistant.helpers.entity_registry"] = er

    dr = types.ModuleType("homeassistant.helpers.device_registry")
    dr.CONNECTION_NETWORK_MAC = "mac"
    dr.CONNECTION_BLUETOOTH = "bluetooth"

    @dataclass
    class DeviceInfo:
        identifiers: set[tuple[str, str]] = field(default_factory=set)
        connections: set[tuple[str, str]] = field(default_factory=set)
        name: str | None = None
        manufacturer: str | None = None
        model: str | None = None

    @dataclass
    class DeviceEntry:
        identifiers: set[tuple[str, str]] = field(default_factory=set)
        id: str = "dev_1"
        name: str | None = None
        model: str | None = None
        connections: set[tuple[str, str]] = field(default_factory=set)
        config_entries: set[str] = field(default_factory=set)

    class _FakeDeviceRegistry:
        def __init__(self) -> None:
            self.devices: dict[str, DeviceEntry] = {}

        def add_device(self, entry: DeviceEntry) -> None:
            self.devices[entry.id] = entry

        def async_get_device(
            self, *, identifiers: set[tuple[str, str]]
        ) -> DeviceEntry | None:
            for dev in self.devices.values():
                if dev.identifiers & identifiers:
                    return dev
            return None

        def async_update_device(
            self,
            device_id: str,
            *,
            name: str | None = None,
            model: str | None = None,
            new_connections: set[tuple[str, str]] | None = None,
            merge_connections: set[tuple[str, str]] | None = None,
        ) -> DeviceEntry | None:
            dev = self.devices.get(device_id)
            if dev is None:
                return None
            if merge_connections is not None and new_connections is not None:
                raise HomeAssistantError(
                    "Cannot define both merge_connections and new_connections"
                )
            if merge_connections is not None:
                for other_id, other in self.devices.items():
                    if other_id != device_id and (
                        other.connections & merge_connections
                    ):
                        raise HomeAssistantError("Connection collision")
                dev.connections = set(dev.connections) | set(merge_connections)
            if new_connections is not None:
                for other_id, other in self.devices.items():
                    if other_id != device_id and (other.connections & new_connections):
                        raise HomeAssistantError("Connection collision")
                dev.connections = set(new_connections)
            if name is not None:
                dev.name = name
            if model is not None:
                dev.model = model
            return dev

    def _get_device_registry(hass: Any) -> _FakeDeviceRegistry:
        if not hasattr(hass, "_device_registry"):
            hass._device_registry = _FakeDeviceRegistry()
        return hass._device_registry

    def _async_entries_for_config_entry(
        registry: _FakeDeviceRegistry, config_entry_id: str
    ) -> list[DeviceEntry]:
        return [
            dev
            for dev in registry.devices.values()
            if config_entry_id in dev.config_entries
        ]

    dr.DeviceInfo = DeviceInfo
    dr.DeviceEntry = DeviceEntry
    dr.async_get = _get_device_registry
    dr.async_entries_for_config_entry = _async_entries_for_config_entry
    sys.modules["homeassistant.helpers.device_registry"] = dr

    entity_mod = types.ModuleType("homeassistant.helpers.entity")

    class Entity:
        _attr_device_info: DeviceInfo | None = None
        _on_remove: list[Callable[[], None]] | None = None
        registry_entry: Any = None

        @property
        def device_info(self) -> DeviceInfo | None:
            return self._attr_device_info

        def async_on_remove(self, func: Callable[[], None]) -> None:
            if self._on_remove is None:
                self._on_remove = []
            self._on_remove.append(func)

        def _call_on_remove_callbacks(self) -> None:
            if self._on_remove is None:
                return
            while self._on_remove:
                self._on_remove.pop()()

        async def async_will_remove_from_hass(self) -> None:
            return None

    entity_mod.Entity = Entity
    sys.modules["homeassistant.helpers.entity"] = entity_mod

    entity_platform = types.ModuleType("homeassistant.helpers.entity_platform")
    entity_platform.AddEntitiesCallback = Any

    class _FakeEntityPlatform:
        def __init__(self) -> None:
            self.registered_services: dict[str, tuple[Any, str]] = {}

        def async_register_entity_service(
            self, name: str, schema: Any, func: str
        ) -> None:
            self.registered_services[name] = (schema, func)

    _current_platform = _FakeEntityPlatform()
    entity_platform.EntityPlatform = _FakeEntityPlatform
    entity_platform.async_get_current_platform = lambda: _current_platform
    sys.modules["homeassistant.helpers.entity_platform"] = entity_platform

    update_coordinator = types.ModuleType("homeassistant.helpers.update_coordinator")

    class UpdateFailed(Exception):
        pass

    class DataUpdateCoordinator(Generic[_T]):
        def __init__(
            self,
            hass: Any,
            logger: Any,
            *,
            config_entry: Any = None,
            name: str = "",
            update_interval: Any = None,
        ) -> None:
            self.hass = hass
            self.logger = logger
            self.config_entry = config_entry
            self.name = name
            self.update_interval = update_interval
            self.data: _T = None  # type: ignore[assignment]
            self.last_update_success = True
            self.updated_count = 0
            self.listener_notified_count = 0
            self._listeners: list[Callable[[], None]] = []

        async def async_config_entry_first_refresh(self) -> None:
            self.data = await self._async_update_data()  # type: ignore[attr-defined]
            self.async_update_listeners()

        def async_set_updated_data(self, data: _T) -> None:
            self.data = data
            self.updated_count += 1
            self.async_update_listeners()

        def async_update_listeners(self) -> None:
            self.listener_notified_count += 1
            for listener in list(self._listeners):
                listener()

        def async_add_listener(
            self, update_callback: Callable[[], None]
        ) -> Callable[[], None]:
            self._listeners.append(update_callback)

            def _remove() -> None:
                if update_callback in self._listeners:
                    self._listeners.remove(update_callback)

            return _remove

    class CoordinatorEntity(Entity, Generic[_T]):
        def __init__(self, coordinator: _T) -> None:
            self.coordinator = coordinator

        @property
        def available(self) -> bool:
            return True

        def _handle_coordinator_update(self) -> None:
            return None

    update_coordinator.DataUpdateCoordinator = DataUpdateCoordinator
    update_coordinator.CoordinatorEntity = CoordinatorEntity
    update_coordinator.UpdateFailed = UpdateFailed
    sys.modules["homeassistant.helpers.update_coordinator"] = update_coordinator

    components = types.ModuleType("homeassistant.components")
    sys.modules["homeassistant.components"] = components

    diagnostics_mod = types.ModuleType("homeassistant.components.diagnostics")

    def async_redact_data(data: Any, to_redact: set[str]) -> Any:
        if isinstance(data, dict):
            return {
                k: "**REDACTED**" if k in to_redact else async_redact_data(v, to_redact)
                for k, v in data.items()
            }
        if isinstance(data, list):
            return [async_redact_data(item, to_redact) for item in data]
        return data

    diagnostics_mod.async_redact_data = async_redact_data
    sys.modules["homeassistant.components.diagnostics"] = diagnostics_mod

    light = types.ModuleType("homeassistant.components.light")
    light.ATTR_BRIGHTNESS = "brightness"
    light.ATTR_EFFECT = "effect"
    light.ATTR_RGB_COLOR = "rgb_color"

    class ColorMode(StrEnum):
        RGB = "rgb"
        ONOFF = "onoff"

    class LightEntityFeature(int):
        EFFECT = 4

    class LightEntity:
        pass

    light.ColorMode = ColorMode
    light.LightEntityFeature = LightEntityFeature
    light.LightEntity = LightEntity
    sys.modules["homeassistant.components.light"] = light

    select_mod = types.ModuleType("homeassistant.components.select")

    class SelectEntity:
        pass

    select_mod.SelectEntity = SelectEntity
    sys.modules["homeassistant.components.select"] = select_mod

    number_mod = types.ModuleType("homeassistant.components.number")

    class NumberMode(StrEnum):
        SLIDER = "slider"

    class NumberEntity:
        pass

    number_mod.NumberMode = NumberMode
    number_mod.NumberEntity = NumberEntity
    sys.modules["homeassistant.components.number"] = number_mod


_install_ha_stubs()
