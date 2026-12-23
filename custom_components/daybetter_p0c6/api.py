from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import logging
import re
from typing import Any

import aiohttp

from .const import (
    API_BASE_URL,
    APP_VERSION,
    DEFAULT_PID,
    DEVICE_VERSION,
    ENDPOINT_CONTROL_DEVICE,
    ENDPOINT_GET_APP_USER,
    ENDPOINT_GET_DEVICE,
    ENDPOINT_GET_MODEL_CLASS,
    ENDPOINT_GET_MODEL_CLASSICS,
    ENDPOINT_GET_MODEL_EDITION,
    ENDPOINT_GET_RHYTHM_MODEL,
    ENDPOINT_LOGIN_EMAIL,
    ENDPOINT_REQUEST_OTP,
    LANGUAGE_TYPE,
    SYSTEM_MODEL,
    USER_AGENT,
)

_LOGGER = logging.getLogger(__name__)

_REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=15)
_EDITION_CONCURRENCY = 5
_MAX_SCENE_PAGES = 10
_HEX_CHARS = frozenset("0123456789ABCDEF")
_AUTH_ERROR_CODES = frozenset({401, 403, 1001, 1002, 1003, 1004, 10001, 10002})
_AUTH_MSG_RE = re.compile(
    r"\b("
    r"unauthorized"
    r"|invalid\s+token"
    r"|token\s+(?:expired|invalid|error|missing)"
    r"|not\s+logged\s+in"
    r"|please\s+log\s*in"
    r"|auth(?:entication)?\s+(?:failed|error|invalid|expired)"
    r")\b",
    re.IGNORECASE,
)
_INVALID_MACS = frozenset({"000000000000", "FFFFFFFFFFFF"})
_MODEL_CLASS_NAMES: dict[int, str] = {
    4: "Landscapes",
    5: "Life",
    6: "Festival",
    7: "Moods",
    8: "Classic",
    11: "Static",
}


def is_valid_token(token: str | None) -> bool:
    """Return True if token is non-empty printable ASCII without whitespace or CTLs."""
    return bool(token) and all(0x21 <= ord(ch) <= 0x7E for ch in token)


@dataclass(slots=True)
class EffectCatalog:
    """Categorized and sorted effect presets for a device PID."""

    by_category: dict[str, dict[str, str]]
    flat: dict[str, str]
    flat_meta: dict[str, tuple[str, str]] = field(default_factory=dict)
    _categories_cache: tuple[str, ...] = field(init=False, repr=False)
    _flat_names_cache: tuple[str, ...] = field(init=False, repr=False)
    _category_effects_cache: dict[str, tuple[str, ...]] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._categories_cache = tuple(self.by_category)
        self._flat_names_cache = tuple(self.flat)
        self._category_effects_cache = {
            category: tuple(items) for category, items in self.by_category.items()
        }

    @classmethod
    def from_categories(cls, raw: dict[str, dict[str, str]]) -> EffectCatalog:
        """Build a sorted EffectCatalog from {category: {name: HEX}}."""
        sorted_categories: dict[str, dict[str, str]] = {}
        flat: dict[str, str] = {}
        flat_meta: dict[str, tuple[str, str]] = {}
        for category in sorted(raw):
            items = raw[category]
            if not items:
                continue
            sorted_items = dict(sorted(items.items(), key=lambda kv: kv[0].lower()))
            sorted_categories[category] = sorted_items
            for name, order in sorted_items.items():
                flat_key = f"{category}: {name}"
                flat[flat_key] = order
                flat_meta[flat_key] = (category, name)
        return cls(by_category=sorted_categories, flat=flat, flat_meta=flat_meta)

    @property
    def categories(self) -> list[str]:
        """Return sorted category names."""
        return list(self._categories_cache)

    @property
    def flat_names(self) -> list[str]:
        """Return sorted flat 'Category: Name' effect keys."""
        return list(self._flat_names_cache)

    def effects_in_category(self, category: str) -> list[str]:
        """Return sorted scene names for a category."""
        return list(self._category_effects_cache.get(category, ()))


EMPTY_EFFECT_CATALOG = EffectCatalog({}, {}, {})


class DayBetterError(Exception):
    """Base exception for DayBetter API errors."""


class DayBetterAuthError(DayBetterError):
    """Authentication or token validation error."""


class DayBetterConnectionError(DayBetterError):
    """Network or connection error."""


@dataclass(slots=True)
class DayBetterUser:
    """Authenticated DayBetter account profile."""

    token: str
    user_group: int
    user_name: str
    email: str


@dataclass(slots=True)
class DayBetterDevice:
    """Representation of a DayBetter Wi-Fi lamp."""

    device_id: int
    topic: str
    name: str
    online: bool
    is_on: bool
    mac: str | None
    wlan_mac: str | None
    mold_pid: str
    rgb_color: tuple[int, int, int] | None = None
    brightness: int | None = None
    effect: str | None = None
    effect_category: str | None = None
    effect_speed: int = 50
    last_ack: str | None = None

    @classmethod
    def from_api(cls, payload: dict[str, Any]) -> DayBetterDevice:
        """Create a device model from a getDevice list item."""
        raw_id = payload["deviceId"]
        if isinstance(raw_id, bool):
            raise TypeError("deviceId cannot be a boolean")
        device_id = int(raw_id)
        topic = str(payload.get("deviceName") or "")
        name = str(payload.get("deviceGroupName") or topic or f"DayBetter {device_id}")
        return cls(
            device_id=device_id,
            topic=topic,
            name=name,
            online=_safe_int(payload.get("deviceState")) == 1,
            is_on=_safe_int(payload.get("deviceSwitchStatus")) == 1,
            mac=normalize_mac(payload.get("deviceMac")),
            wlan_mac=normalize_mac(payload.get("deviceWlanMac")),
            mold_pid=str(payload.get("deviceMoldPid") or DEFAULT_PID),
        )


def _safe_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def normalize_mac(value: Any) -> str | None:
    """Normalize a 12-hex MAC address to canonical uppercase colon-separated form."""
    if not value or not isinstance(value, str):
        return None
    hex_only = value.strip().replace(":", "").replace("-", "").upper()
    if (
        len(hex_only) != 12
        or any(ch not in _HEX_CHARS for ch in hex_only)
        or hex_only in _INVALID_MACS
    ):
        return None
    return ":".join(hex_only[i : i + 2] for i in range(0, 12, 2))


def is_placeholder_mac(value: Any) -> bool:
    """Return True if value is a known placeholder MAC (all zeros or all Fs)."""
    if not value or not isinstance(value, str):
        return False
    hex_only = value.strip().replace(":", "").replace("-", "").upper()
    return hex_only in _INVALID_MACS


def _is_auth_failure(code: Any, message: str) -> bool:
    try:
        numeric_code = int(code)
    except (TypeError, ValueError):
        numeric_code = None
    if numeric_code in _AUTH_ERROR_CODES:
        return True
    return bool(_AUTH_MSG_RE.search(message))


def _format_connection_error(err: BaseException) -> str:
    """Format a connection or timeout error so logs never end with a blank message."""
    detail = str(err).strip()
    if detail:
        return detail
    if isinstance(err, TimeoutError):
        total = _REQUEST_TIMEOUT.total
        return (
            f"request timed out after {total:g}s"
            if total is not None
            else "request timed out"
        )
    return type(err).__name__


class DayBetterApiClient:
    """Async REST client for the DayBetter cloud API."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        token: str | None = None,
    ) -> None:
        self._session = session
        self._token = token

    @property
    def token(self) -> str | None:
        """Return the current bearer token."""
        return self._token

    @token.setter
    def token(self, value: str | None) -> None:
        self._token = value

    def _base_headers(self, *, include_auth: bool = True) -> dict[str, str]:
        headers = {
            "appVersion": APP_VERSION,
            "languageType": LANGUAGE_TYPE,
            "systemModel": SYSTEM_MODEL,
            "User-Agent": USER_AGENT,
        }
        if include_auth:
            if not self._token:
                raise DayBetterAuthError("No token configured")
            if not is_valid_token(self._token):
                raise DayBetterAuthError(
                    "Invalid request header: token contains disallowed characters"
                )
            headers["Authorization"] = self._token
        return headers

    async def _post(
        self,
        endpoint: str,
        *,
        json_body: dict[str, Any] | None = None,
        form_empty: bool = False,
        include_auth: bool = True,
        retry_on_disconnect: bool = False,
    ) -> Any:
        url = f"{API_BASE_URL}{endpoint}"
        headers = self._base_headers(include_auth=include_auth)
        kwargs: dict[str, Any] = {"headers": headers, "timeout": _REQUEST_TIMEOUT}

        if form_empty:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            kwargs["data"] = ""
        else:
            headers["Content-Type"] = "application/json; charset=utf-8"
            kwargs["json"] = json_body if json_body is not None else {}

        attempts = 2 if retry_on_disconnect else 1
        body: Any = None
        for attempt in range(attempts):
            try:
                async with self._session.post(url, **kwargs) as response:
                    if response.status in (401, 403):
                        raise DayBetterAuthError(
                            f"Authentication failed with HTTP {response.status}"
                        )
                    if response.status >= 400:
                        raise DayBetterConnectionError(
                            f"HTTP {response.status} calling {endpoint}"
                        )
                    try:
                        body = await response.json(content_type=None)
                    except ValueError as err:
                        raise DayBetterError(
                            f"Invalid JSON response from {endpoint}"
                        ) from err
                break
            except aiohttp.ServerDisconnectedError as err:
                if attempt + 1 < attempts:
                    _LOGGER.debug(
                        "Server disconnected calling %s; retrying once", endpoint
                    )
                    continue
                raise DayBetterConnectionError(
                    f"Connection error calling {endpoint}: {_format_connection_error(err)}"
                ) from err
            except (TimeoutError, aiohttp.ClientError) as err:
                raise DayBetterConnectionError(
                    f"Connection error calling {endpoint}: {_format_connection_error(err)}"
                ) from err
            except ValueError as err:
                raise DayBetterError(
                    f"Invalid request parameter for {endpoint}: {err}"
                ) from err

        if not isinstance(body, dict):
            raise DayBetterError(
                f"Unexpected JSON payload type from {endpoint}: {type(body).__name__}"
            )

        code = body.get("code")
        message = str(body.get("message") or "")
        if code != 1:
            if _is_auth_failure(code, message):
                raise DayBetterAuthError(
                    f"Authentication error ({code}): {message or 'invalid token'}"
                )
            raise DayBetterError(
                f"API error on {endpoint} (code={code}): {message or 'unknown error'}"
            )
        return body.get("data")

    async def async_request_email_otp(self, email: str) -> None:
        """Request a 6-digit email login OTP."""
        await self._post(
            ENDPOINT_REQUEST_OTP,
            json_body={"accountType": 0, "userEmail": email},
            include_auth=False,
        )

    async def async_login_email(self, email: str, otp_code: str) -> DayBetterUser:
        """Verify email OTP and obtain a session token and user group."""
        data = await self._post(
            ENDPOINT_LOGIN_EMAIL,
            json_body={"code": otp_code.strip(), "account": email.strip()},
            include_auth=False,
        )
        if (
            not isinstance(data, dict)
            or not data.get("userToken")
            or data.get("userGroup") is None
        ):
            raise DayBetterAuthError("Login response missing required account fields")

        raw_group = data["userGroup"]
        if isinstance(raw_group, bool):
            raise DayBetterAuthError("Login response has invalid userGroup")
        try:
            user_group = int(raw_group)
        except (TypeError, ValueError) as err:
            raise DayBetterAuthError("Login response has invalid userGroup") from err

        token = str(data["userToken"]).strip()
        if not is_valid_token(token):
            raise DayBetterAuthError("Login response returned an invalid token")
        self._token = token
        user_name = str(data.get("userName") or email)
        user_email = str(data.get("userMailbox") or email)
        return DayBetterUser(
            token=token,
            user_group=user_group,
            user_name=user_name,
            email=user_email,
        )

    async def async_get_app_user(self) -> DayBetterUser:
        """Validate the current token and return account metadata."""
        data = await self._post(
            ENDPOINT_GET_APP_USER,
            form_empty=True,
            include_auth=True,
            retry_on_disconnect=True,
        )
        if not isinstance(data, dict) or data.get("userGroup") is None:
            raise DayBetterAuthError("Token validation response missing userGroup")
        raw_group = data["userGroup"]
        if isinstance(raw_group, bool):
            raise DayBetterAuthError("Token validation response has invalid userGroup")
        try:
            user_group = int(raw_group)
        except (TypeError, ValueError) as err:
            raise DayBetterAuthError(
                "Token validation response has invalid userGroup"
            ) from err
        return DayBetterUser(
            token=self._token or "",
            user_group=user_group,
            user_name=str(data.get("userName") or ""),
            email=str(data.get("userMailbox") or data.get("userName") or ""),
        )

    async def async_get_devices(self, group_id: int) -> list[DayBetterDevice]:
        """Fetch all devices belonging to a user group."""
        data = await self._post(
            ENDPOINT_GET_DEVICE,
            json_body={"groupId": group_id},
            retry_on_disconnect=True,
        )
        if not isinstance(data, list):
            return []
        devices: list[DayBetterDevice] = []
        for item in data:
            if not isinstance(item, dict) or item.get("deviceId") is None:
                continue
            try:
                devices.append(DayBetterDevice.from_api(item))
            except (TypeError, ValueError) as err:
                _LOGGER.warning("Skipping malformed device payload: %s", err)
        return devices

    async def async_set_power(self, device_id: int, is_on: bool) -> None:
        """Turn a device on or off via the REST control endpoint."""
        await self._post(
            ENDPOINT_CONTROL_DEVICE,
            json_body={
                "deviceSwitchStatus": 1 if is_on else 0,
                "deviceId": device_id,
            },
        )

    async def async_get_model_classes(
        self, device_pid: str = DEFAULT_PID
    ) -> list[dict[str, Any]]:
        """Fetch scene category descriptors for a device PID."""
        data = await self._post(
            ENDPOINT_GET_MODEL_CLASS,
            json_body={
                "devicePid": device_pid,
                "versionNumber": APP_VERSION,
                "appLanguage": LANGUAGE_TYPE,
            },
            retry_on_disconnect=True,
        )
        if not isinstance(data, list):
            return []
        return [item for item in data if isinstance(item, dict)]

    async def async_get_classic_scenes(
        self, device_pid: str = DEFAULT_PID
    ) -> dict[str, str]:
        """Fetch classic scene presets mapped as {name: HEX_COMMAND}."""
        effects: dict[str, str] = {}
        seen_groups = 0
        for page in range(1, _MAX_SCENE_PAGES + 1):
            data = await self._post(
                ENDPOINT_GET_MODEL_CLASSICS,
                json_body={
                    "devicePid": device_pid,
                    "limit": 1000,
                    "page": page,
                    "deviceVersion": DEVICE_VERSION,
                    "versionNumber": APP_VERSION,
                    "appLanguage": LANGUAGE_TYPE,
                },
                retry_on_disconnect=True,
            )
            if not isinstance(data, dict):
                break
            groups = data.get("list") or []
            if not groups:
                break
            prev_count = len(effects)
            for group in groups:
                if not isinstance(group, dict):
                    continue
                for item in group.get("modelClassicsAppQoList") or []:
                    if not isinstance(item, dict):
                        continue
                    _add_effect(effects, item.get("modelName"), item.get("modelOrder"))
            if len(effects) == prev_count:
                break
            seen_groups += len(groups)
            pages = _safe_int(data.get("pages"), default=0)
            total = _safe_int(data.get("total"), default=0)
            if (pages and page >= pages) or not total or seen_groups >= total:
                break
        return effects

    async def async_get_edition_scenes(
        self, model_class_id: int, device_pid: str = DEFAULT_PID
    ) -> dict[str, str]:
        """Fetch edition scenes for a specific model class ID."""
        effects: dict[str, str] = {}
        seen_items = 0
        for page in range(1, _MAX_SCENE_PAGES + 1):
            data = await self._post(
                ENDPOINT_GET_MODEL_EDITION,
                json_body={
                    "devicePid": device_pid,
                    "limit": 1000,
                    "page": page,
                    "deviceVersion": DEVICE_VERSION,
                    "versionNumber": APP_VERSION,
                    "appLanguage": LANGUAGE_TYPE,
                    "modelClassId": model_class_id,
                },
                retry_on_disconnect=True,
            )
            if not isinstance(data, dict):
                break
            items = data.get("list") or []
            if not items:
                break
            prev_count = len(effects)
            for item in items:
                if not isinstance(item, dict):
                    continue
                _add_effect(effects, item.get("modelName"), item.get("modelOrder"))
            if len(effects) == prev_count:
                break
            seen_items += len(items)
            pages = _safe_int(data.get("pages"), default=0)
            total = _safe_int(data.get("total"), default=0)
            if (pages and page >= pages) or not total or seen_items >= total:
                break
        return effects

    async def async_get_rhythm_effects(
        self, device_pid: str = DEFAULT_PID
    ) -> dict[str, str]:
        """Fetch on-device microphone rhythm presets mapped as {name: HEX_COMMAND}."""
        data = await self._post(
            ENDPOINT_GET_RHYTHM_MODEL,
            json_body={
                "devicePid": device_pid,
                "deviceVersion": DEVICE_VERSION,
                "versionNumber": APP_VERSION,
                "appLanguage": LANGUAGE_TYPE,
            },
            retry_on_disconnect=True,
        )
        effects: dict[str, str] = {}
        if not isinstance(data, dict):
            return effects
        for item in data.get("deviceList") or []:
            if not isinstance(item, dict):
                continue
            _add_effect(effects, item.get("rhythmName"), item.get("rhythmOrder"))
        return effects

    async def async_get_effect_catalog(
        self, device_pid: str = DEFAULT_PID
    ) -> EffectCatalog:
        """Fetch categorized, sorted scene and on-device rhythm presets concurrently."""
        by_category: dict[str, dict[str, str]] = {}

        classes_res, classics_res, rhythms_res = await asyncio.gather(
            self.async_get_model_classes(device_pid),
            self.async_get_classic_scenes(device_pid),
            self.async_get_rhythm_effects(device_pid),
            return_exceptions=True,
        )

        for result in (classes_res, classics_res, rhythms_res):
            if isinstance(result, BaseException) and not isinstance(result, Exception):
                raise result

        for label, result in (
            ("model classes", classes_res),
            ("classic scenes", classics_res),
            ("rhythm effects", rhythms_res),
        ):
            if isinstance(result, DayBetterAuthError):
                raise result
            if isinstance(result, DayBetterError):
                _LOGGER.warning(
                    "Failed to load %s for %s: %s", label, device_pid, result
                )
            elif isinstance(result, BaseException):
                raise result

        classes = classes_res if isinstance(classes_res, list) else []
        semaphore = asyncio.Semaphore(_EDITION_CONCURRENCY)

        async def _fetch_edition(
            model_class: dict[str, Any],
        ) -> tuple[str, dict[str, str]] | None:
            class_id = model_class.get("modelClassId")
            if class_id is None or isinstance(class_id, bool):
                return None
            try:
                numeric_id = int(class_id)
            except (TypeError, ValueError) as err:
                _LOGGER.warning("Skipping invalid modelClassId %r: %s", class_id, err)
                return None
            async with semaphore:
                edition = await self.async_get_edition_scenes(numeric_id, device_pid)
            if not edition:
                return None
            raw_cat_name = str(model_class.get("modelClassName") or "").strip()
            cat_name = (
                raw_cat_name
                or _MODEL_CLASS_NAMES.get(numeric_id)
                or f"Scene {numeric_id}"
            )
            return cat_name, edition

        if classes:
            edition_results = await asyncio.gather(
                *(_fetch_edition(mc) for mc in classes),
                return_exceptions=True,
            )
            for res in edition_results:
                if isinstance(res, BaseException) and not isinstance(res, Exception):
                    raise res
            for res in edition_results:
                if isinstance(res, DayBetterAuthError):
                    raise res
                if isinstance(res, DayBetterError):
                    _LOGGER.warning(
                        "Failed to load edition scenes for %s: %s", device_pid, res
                    )
                    continue
                if isinstance(res, BaseException):
                    raise res
                if res is not None:
                    cat_name, edition = res
                    bucket = by_category.setdefault(cat_name, {})
                    for name, order in edition.items():
                        bucket.setdefault(name, order)

        if isinstance(classics_res, dict) and classics_res:
            bucket = by_category.setdefault("Classic", {})
            for name, order in classics_res.items():
                bucket.setdefault(name, order)

        if isinstance(rhythms_res, dict) and rhythms_res:
            bucket = by_category.setdefault("Rhythm", {})
            for name, order in rhythms_res.items():
                bucket.setdefault(name, order)

        catalog = EffectCatalog.from_categories(by_category)
        _LOGGER.debug(
            "Loaded %d effects across %d categories for PID %s (%s)",
            len(catalog.flat),
            len(catalog.by_category),
            device_pid,
            catalog.categories,
        )
        return catalog


def _add_effect(target: dict[str, str], name: Any, order: Any) -> None:
    if not name or not order:
        return
    clean_name = str(name).strip()
    clean_order = str(order).strip().replace(" ", "").upper()
    if (
        not clean_name
        or not clean_order
        or len(clean_order) % 2 != 0
        or any(ch not in _HEX_CHARS for ch in clean_order)
    ):
        return
    target.setdefault(clean_name, clean_order)
