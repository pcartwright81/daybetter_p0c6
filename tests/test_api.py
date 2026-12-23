from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest

from custom_components.daybetter_p0c6.api import (
    DayBetterApiClient,
    DayBetterAuthError,
    DayBetterError,
)
from custom_components.daybetter_p0c6.const import (
    API_BASE_URL,
    ENDPOINT_CONTROL_DEVICE,
    ENDPOINT_GET_APP_USER,
    ENDPOINT_GET_DEVICE,
    ENDPOINT_GET_MODEL_CLASS,
    ENDPOINT_GET_MODEL_CLASSICS,
    ENDPOINT_GET_MODEL_EDITION,
    ENDPOINT_GET_RHYTHM_MODEL,
    ENDPOINT_LOGIN_EMAIL,
    ENDPOINT_REQUEST_OTP,
)


@dataclass
class _FakeResponse:
    payload: Any
    status: int = 200
    json_error: Exception | None = None

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def json(self, *, content_type: str | None = None) -> Any:
        if self.json_error is not None:
            raise self.json_error
        return self.payload


class _FakeSession:
    def __init__(
        self,
        responses: dict[str, _FakeResponse | list[_FakeResponse]],
        *,
        post_error: Exception | None = None,
    ) -> None:
        self._responses = responses
        self._post_error = post_error
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def post(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.calls.append((url, kwargs))
        if self._post_error is not None:
            raise self._post_error
        endpoint = url.removeprefix(API_BASE_URL)
        entry = self._responses[endpoint]
        if isinstance(entry, list):
            return entry.pop(0)
        return entry


async def test_email_otp_and_login_flow() -> None:
    session = _FakeSession(
        {
            ENDPOINT_REQUEST_OTP: _FakeResponse(
                {"code": 1, "message": "success", "data": None}
            ),
            ENDPOINT_LOGIN_EMAIL: _FakeResponse(
                {
                    "code": 1,
                    "message": "success",
                    "data": {
                        "userToken": "tok_abc",
                        "userName": "user@example.com",
                        "userGroup": 1000001,
                    },
                }
            ),
        }
    )
    client = DayBetterApiClient(session)  # type: ignore[arg-type]

    await client.async_request_email_otp("user@example.com")
    user = await client.async_login_email("user@example.com", "123456")

    assert user.token == "tok_abc"
    assert user.user_group == 1000001
    assert user.email == "user@example.com"
    assert client.token == "tok_abc"

    otp_url, otp_kwargs = session.calls[0]
    assert otp_url.endswith(ENDPOINT_REQUEST_OTP)
    assert otp_kwargs["json"] == {"accountType": 0, "userEmail": "user@example.com"}
    assert "Authorization" not in otp_kwargs["headers"]

    login_url, login_kwargs = session.calls[1]
    assert login_url.endswith(ENDPOINT_LOGIN_EMAIL)
    assert login_kwargs["json"] == {"code": "123456", "account": "user@example.com"}


async def test_login_email_validates_user_group_before_setting_token() -> None:
    session = _FakeSession(
        {
            ENDPOINT_LOGIN_EMAIL: _FakeResponse(
                {
                    "code": 1,
                    "message": "success",
                    "data": {"userToken": "tok_new"},
                }
            )
        }
    )
    client = DayBetterApiClient(session, token="tok_existing")  # type: ignore[arg-type]

    with pytest.raises(DayBetterAuthError):
        await client.async_login_email("user@example.com", "123456")

    assert client.token == "tok_existing"


async def test_get_app_user_uses_form_urlencoded_empty_body() -> None:
    session = _FakeSession(
        {
            ENDPOINT_GET_APP_USER: _FakeResponse(
                {
                    "code": 1,
                    "message": "success",
                    "data": {
                        "userName": "testuser",
                        "userMailbox": "user@example.com",
                        "userGroup": 1000001,
                    },
                }
            )
        }
    )
    client = DayBetterApiClient(session, token="tok_live")  # type: ignore[arg-type]

    user = await client.async_get_app_user()

    assert user.user_group == 1000001
    assert user.email == "user@example.com"
    _, kwargs = session.calls[0]
    assert kwargs["headers"]["Authorization"] == "tok_live"
    assert kwargs["headers"]["Content-Type"] == "application/x-www-form-urlencoded"
    assert kwargs["data"] == ""
    assert "json" not in kwargs


async def test_get_devices_handles_null_fields_and_set_power() -> None:
    session = _FakeSession(
        {
            ENDPOINT_GET_DEVICE: _FakeResponse(
                {
                    "code": 1,
                    "message": "success",
                    "data": [
                        {
                            "deviceId": 100001,
                            "deviceName": "DEVTOPIC0001",
                            "deviceGroupName": "Bedroom Lamp",
                            "deviceState": 1,
                            "deviceSwitchStatus": 1,
                            "deviceMac": "AA:BB:CC:DD:EE:01",
                            "deviceWlanMac": "AA:BB:CC:DD:EE:02",
                            "deviceMoldPid": "P0C6",
                        },
                        {
                            "deviceId": 100002,
                            "deviceName": "DEVTOPIC0002",
                            "deviceGroupName": "Desk Lamp",
                            "deviceState": None,
                            "deviceSwitchStatus": None,
                            "deviceMac": "AA:BB:CC:DD:EE:03",
                            "deviceWlanMac": "AA:BB:CC:DD:EE:04",
                            "deviceMoldPid": "P0C6",
                        },
                    ],
                }
            ),
            ENDPOINT_CONTROL_DEVICE: _FakeResponse(
                {"code": 1, "message": "success", "data": None}
            ),
        }
    )
    client = DayBetterApiClient(session, token="tok_live")  # type: ignore[arg-type]

    devices = await client.async_get_devices(1000001)
    assert len(devices) == 2
    assert devices[0].device_id == 100001
    assert devices[0].topic == "DEVTOPIC0001"
    assert devices[0].name == "Bedroom Lamp"
    assert devices[0].online is True
    assert devices[0].is_on is True
    assert devices[0].wlan_mac == "AA:BB:CC:DD:EE:02"
    assert devices[1].online is False
    assert devices[1].is_on is False

    await client.async_set_power(100002, True)
    _, kwargs = session.calls[1]
    assert kwargs["json"] == {"deviceSwitchStatus": 1, "deviceId": 100002}


async def test_get_effect_catalog_aggregates_classics_editions_and_rhythms() -> None:
    session = _FakeSession(
        {
            ENDPOINT_GET_MODEL_CLASSICS: _FakeResponse(
                {
                    "code": 1,
                    "message": "success",
                    "data": {
                        "list": [
                            {
                                "modelClassicsAppQoList": [
                                    {
                                        "modelName": "Warm Fade",
                                        "modelOrder": "a009082a070200",
                                    }
                                ]
                            }
                        ]
                    },
                }
            ),
            ENDPOINT_GET_MODEL_CLASS: _FakeResponse(
                {
                    "code": 1,
                    "message": "success",
                    "data": [{"modelClassId": 6}, {"modelClassId": 7}],
                }
            ),
            ENDPOINT_GET_MODEL_EDITION: [
                _FakeResponse(
                    {
                        "code": 1,
                        "message": "success",
                        "data": {
                            "list": [
                                {
                                    "modelName": "Duskglow",
                                    "modelOrder": '{"NAME":"test","ACTION":5}',
                                },
                                {
                                    "modelName": "Christmas",
                                    "modelOrder": "a009042270FF",
                                },
                            ]
                        },
                    }
                ),
                _FakeResponse(
                    {
                        "code": 1,
                        "message": "success",
                        "data": {
                            "list": [
                                {
                                    "modelName": "Pleasure",
                                    "modelOrder": "a0090428F0F8",
                                }
                            ]
                        },
                    }
                ),
            ],
            ENDPOINT_GET_RHYTHM_MODEL: _FakeResponse(
                {
                    "code": 1,
                    "message": "success",
                    "data": {
                        "deviceList": [
                            {"rhythmName": "Spectrum", "rhythmOrder": "a00904311122"}
                        ],
                        "phoneList": [
                            {"rhythmName": "Pulse", "rhythmOrder": "a00904323344"}
                        ],
                    },
                }
            ),
        }
    )
    client = DayBetterApiClient(session, token="tok_live")  # type: ignore[arg-type]

    catalog = await client.async_get_effect_catalog("P0C6")

    assert catalog.flat == {
        "Classic: Warm Fade": "A009082A070200",
        "Festival: Christmas": "A009042270FF",
        "Moods: Pleasure": "A0090428F0F8",
        "Rhythm: Spectrum": "A00904311122",
    }
    assert list(catalog.flat) == [
        "Classic: Warm Fade",
        "Festival: Christmas",
        "Moods: Pleasure",
        "Rhythm: Spectrum",
    ]


async def test_effect_catalog_propagates_auth_errors() -> None:
    session = _FakeSession(
        {
            ENDPOINT_GET_MODEL_CLASS: _FakeResponse(
                {"code": 401, "message": "token expired", "data": None}, status=401
            ),
            ENDPOINT_GET_MODEL_CLASSICS: _FakeResponse(
                {"code": 1, "message": "success", "data": {"list": []}}
            ),
            ENDPOINT_GET_RHYTHM_MODEL: _FakeResponse(
                {"code": 1, "message": "success", "data": {"deviceList": []}}
            ),
        }
    )
    client = DayBetterApiClient(session, token="expired")  # type: ignore[arg-type]

    with pytest.raises(DayBetterAuthError):
        await client.async_get_effect_catalog("P0C6")


async def test_malformed_json_and_header_value_errors() -> None:
    non_dict_session = _FakeSession(
        {ENDPOINT_GET_DEVICE: _FakeResponse(payload=["unexpected", "list"])}
    )
    client = DayBetterApiClient(non_dict_session, token="tok_live")  # type: ignore[arg-type]
    with pytest.raises(DayBetterError, match="Unexpected JSON payload type"):
        await client.async_get_devices(1000001)

    header_err_session = _FakeSession({})
    bad_client = DayBetterApiClient(header_err_session, token="bad\ntoken")  # type: ignore[arg-type]
    with pytest.raises(DayBetterAuthError, match="Invalid request header"):
        await bad_client.async_get_app_user()
    assert header_err_session.calls == []

    # Unrelated ValueError inside session.post must NOT trigger DayBetterAuthError
    param_err_session = _FakeSession({}, post_error=ValueError("invalid json value"))
    ok_client = DayBetterApiClient(param_err_session, token="tok_live")  # type: ignore[arg-type]
    with pytest.raises(DayBetterError) as exc_info:
        await ok_client.async_get_devices(1000001)
    assert not isinstance(exc_info.value, DayBetterAuthError)


async def test_auth_errors_raise_daybetter_auth_error() -> None:
    session = _FakeSession(
        {
            ENDPOINT_GET_APP_USER: _FakeResponse(
                {"code": 401, "message": "token expired", "data": None},
                status=401,
            ),
            ENDPOINT_GET_DEVICE: [
                _FakeResponse({"code": 0, "message": "something failed", "data": None}),
                _FakeResponse({"code": 0, "message": "request expired", "data": None}),
                _FakeResponse(
                    {"code": 0, "message": "too many login attempts", "data": None}
                ),
            ],
        }
    )
    client = DayBetterApiClient(session, token="expired")  # type: ignore[arg-type]

    with pytest.raises(DayBetterAuthError):
        await client.async_get_app_user()

    for _ in range(3):
        with pytest.raises(DayBetterError) as exc_info:
            await client.async_get_devices(1000001)
        assert not isinstance(exc_info.value, DayBetterAuthError)


async def test_get_devices_normalizes_and_filters_placeholder_macs() -> None:
    session = _FakeSession(
        {
            ENDPOINT_GET_DEVICE: _FakeResponse(
                {
                    "code": 1,
                    "message": "success",
                    "data": [
                        {
                            "deviceId": 1,
                            "deviceName": "DEV1",
                            "deviceMac": "00:00:00:00:00:00",
                            "deviceWlanMac": "aabb-ccdd-ee01",
                        },
                        {
                            "deviceId": 2,
                            "deviceName": "DEV2",
                            "deviceMac": "FF:FF:FF:FF:FF:FF",
                            "deviceWlanMac": "not-a-mac",
                        },
                    ],
                }
            )
        }
    )
    client = DayBetterApiClient(session, token="tok_live")  # type: ignore[arg-type]
    devices = await client.async_get_devices(1000001)
    assert devices[0].mac is None
    assert devices[0].wlan_mac == "AA:BB:CC:DD:EE:01"
    assert devices[1].mac is None
    assert devices[1].wlan_mac is None


async def test_effect_catalog_propagates_cancelled_error_before_auth_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    client = DayBetterApiClient(_FakeSession({}), token="tok")  # type: ignore[arg-type]

    async def _auth_fail(device_pid: str = "P0C6") -> list[dict[str, Any]]:
        raise DayBetterAuthError("expired")

    async def _cancel(device_pid: str = "P0C6") -> dict[str, str]:
        raise asyncio.CancelledError

    async def _ok(device_pid: str = "P0C6") -> dict[str, str]:
        return {}

    monkeypatch.setattr(client, "async_get_model_classes", _auth_fail)
    monkeypatch.setattr(client, "async_get_classic_scenes", _cancel)
    monkeypatch.setattr(client, "async_get_rhythm_effects", _ok)

    with pytest.raises(asyncio.CancelledError):
        await client.async_get_effect_catalog("P0C6")


async def test_missing_token_fails_fast_bool_device_id_skipped_and_pagination() -> None:
    empty_session = _FakeSession({})
    no_tok_client = DayBetterApiClient(empty_session, token=None)  # type: ignore[arg-type]
    with pytest.raises(DayBetterAuthError, match="No token configured"):
        await no_tok_client.async_get_devices(1000001)
    assert empty_session.calls == []

    session = _FakeSession(
        {
            ENDPOINT_GET_DEVICE: _FakeResponse(
                {
                    "code": 1,
                    "message": "success",
                    "data": [
                        {"deviceId": True, "deviceName": "BAD"},
                        {"deviceId": 7, "deviceName": "GOOD"},
                    ],
                }
            ),
            ENDPOINT_GET_MODEL_EDITION: [
                _FakeResponse(
                    {
                        "code": 1,
                        "message": "success",
                        "data": {
                            "total": 2,
                            "list": [{"modelName": "SceneA", "modelOrder": "A0090422"}],
                        },
                    }
                ),
                _FakeResponse(
                    {
                        "code": 1,
                        "message": "success",
                        "data": {
                            "total": 2,
                            "list": [{"modelName": "SceneB", "modelOrder": "A0090423"}],
                        },
                    }
                ),
            ],
        }
    )
    client = DayBetterApiClient(session, token="tok_live")  # type: ignore[arg-type]
    devices = await client.async_get_devices(1000001)
    assert [d.device_id for d in devices] == [7]

    scenes = await client.async_get_edition_scenes(6, "P0C6")
    assert scenes == {"SceneA": "A0090422", "SceneB": "A0090423"}


async def test_catalog_immutable_copies_pagination_short_circuit_and_login_guards() -> (
    None
):
    from custom_components.daybetter_p0c6.api import (
        EMPTY_EFFECT_CATALOG,
        EffectCatalog,
    )

    # Mutating returned lists must NOT corrupt EffectCatalog or EMPTY_EFFECT_CATALOG
    cat = EffectCatalog.from_categories({"Classic": {"Flow": "A009082A070200"}})
    cat.categories.append("Hacked")
    cat.flat_names.append("Hacked: X")
    cat.effects_in_category("Classic").append("Evil")
    EMPTY_EFFECT_CATALOG.categories.append("Polluted")
    assert cat.categories == ["Classic"]
    assert cat.flat_names == ["Classic: Flow"]
    assert cat.effects_in_category("Classic") == ["Flow"]
    assert EMPTY_EFFECT_CATALOG.categories == []

    # Server repeating identical page breaks immediately instead of looping 10 times
    repeat_session = _FakeSession(
        {
            ENDPOINT_GET_MODEL_EDITION: _FakeResponse(
                {
                    "code": 1,
                    "message": "success",
                    "data": {
                        "total": 999,
                        "list": [{"modelName": "Same", "modelOrder": "A0090422"}],
                    },
                }
            )
        }
    )
    client = DayBetterApiClient(repeat_session, token="tok_live")  # type: ignore[arg-type]
    assert await client.async_get_edition_scenes(6, "P0C6") == {"Same": "A0090422"}
    assert len(repeat_session.calls) == 2

    # Login rejects bool userGroup and invalid tokens
    bad_login_session = _FakeSession(
        {
            ENDPOINT_LOGIN_EMAIL: [
                _FakeResponse(
                    {
                        "code": 1,
                        "message": "ok",
                        "data": {"userToken": "good_tok", "userGroup": True},
                    }
                ),
                _FakeResponse(
                    {
                        "code": 1,
                        "message": "ok",
                        "data": {"userToken": "bad\ntoken", "userGroup": 42},
                    }
                ),
            ]
        }
    )
    login_client = DayBetterApiClient(bad_login_session)  # type: ignore[arg-type]
    with pytest.raises(DayBetterAuthError, match="invalid userGroup"):
        await login_client.async_login_email("a@b.com", "123456")
    with pytest.raises(DayBetterAuthError, match="invalid token"):
        await login_client.async_login_email("a@b.com", "123456")


async def test_effect_catalog_skips_bool_class_id_and_whitespace_category_name() -> (
    None
):
    session = _FakeSession(
        {
            ENDPOINT_GET_MODEL_CLASS: _FakeResponse(
                {
                    "code": 1,
                    "message": "ok",
                    "data": [
                        {"modelClassId": True, "modelClassName": "BadBool"},
                        {"modelClassId": 6, "modelClassName": "   "},
                    ],
                }
            ),
            ENDPOINT_GET_MODEL_CLASSICS: _FakeResponse(
                {"code": 1, "message": "ok", "data": {"list": []}}
            ),
            ENDPOINT_GET_RHYTHM_MODEL: _FakeResponse(
                {"code": 1, "message": "ok", "data": {"deviceList": []}}
            ),
            ENDPOINT_GET_MODEL_EDITION: _FakeResponse(
                {
                    "code": 1,
                    "message": "ok",
                    "data": {
                        "list": [{"modelName": "Sunset", "modelOrder": "A009042270FF"}]
                    },
                }
            ),
        }
    )
    client = DayBetterApiClient(session, token="tok_live")  # type: ignore[arg-type]
    catalog = await client.async_get_effect_catalog("P0C6")
    assert catalog.categories == ["Festival"]
    assert catalog.flat == {"Festival: Sunset": "A009042270FF"}


async def test_connection_errors_never_blank_and_reads_retry_on_server_disconnect() -> (
    None
):
    import aiohttp

    from custom_components.daybetter_p0c6.api import DayBetterConnectionError

    # Bare TimeoutError() has empty str(err) in Python 3.12; error message must remain informative
    timeout_session = _FakeSession({}, post_error=TimeoutError())
    timeout_client = DayBetterApiClient(timeout_session, token="tok_live")  # type: ignore[arg-type]
    with pytest.raises(
        DayBetterConnectionError,
        match=r"Connection error calling /device/app/getDevice: request timed out after 15s",
    ):
        await timeout_client.async_get_devices(1000001)
    assert len(timeout_session.calls) == 1

    # Bare aiohttp.ClientError() falls back to exception class name
    bare_client_err_session = _FakeSession({}, post_error=aiohttp.ClientError())
    bare_client = DayBetterApiClient(bare_client_err_session, token="tok_live")  # type: ignore[arg-type]
    with pytest.raises(
        DayBetterConnectionError,
        match=r"Connection error calling /device/app/getDevice: ClientError",
    ):
        await bare_client.async_get_devices(1000001)

    # Idempotent read retries once on ServerDisconnectedError (stale pooled keep-alive socket)
    class _FlakyDisconnectSession:
        def __init__(self) -> None:
            self.calls = 0

        def post(self, url: str, **kwargs: Any) -> _FakeResponse:
            self.calls += 1
            if self.calls == 1:
                raise aiohttp.ServerDisconnectedError()
            return _FakeResponse(
                {
                    "code": 1,
                    "message": "success",
                    "data": [{"deviceId": 100001, "deviceName": "DEV1"}],
                }
            )

    flaky_session = _FlakyDisconnectSession()
    retry_client = DayBetterApiClient(flaky_session, token="tok_live")  # type: ignore[arg-type]
    devices = await retry_client.async_get_devices(1000001)
    assert [d.device_id for d in devices] == [100001]
    assert flaky_session.calls == 2

    # Non-idempotent power mutation does NOT retry on ServerDisconnectedError
    disconnect_session = _FakeSession({}, post_error=aiohttp.ServerDisconnectedError())
    mutate_client = DayBetterApiClient(disconnect_session, token="tok_live")  # type: ignore[arg-type]
    with pytest.raises(
        DayBetterConnectionError,
        match=r"Connection error calling /device/app/controlDeviceInList: Server disconnected",
    ):
        await mutate_client.async_set_power(100001, True)
    assert len(disconnect_session.calls) == 1
