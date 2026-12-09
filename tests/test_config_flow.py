from __future__ import annotations

from typing import Any

from homeassistant.config_entries import AbortFlow, ConfigEntry
from homeassistant.core import HomeAssistant
import pytest

from custom_components.daybetter_p0c6.api import (
    DayBetterAuthError,
    DayBetterConnectionError,
    DayBetterUser,
)
from custom_components.daybetter_p0c6.config_flow import (
    STEP_EMAIL_SCHEMA,
    STEP_TOKEN_SCHEMA,
    DayBetterConfigFlow,
)
from custom_components.daybetter_p0c6.const import (
    CONF_EMAIL,
    CONF_OTP_CODE,
    CONF_TOKEN,
    CONF_USER_GROUP,
)


def _make_flow() -> DayBetterConfigFlow:
    flow = DayBetterConfigFlow()
    flow.hass = HomeAssistant()
    return flow


def test_token_and_email_schemas_use_proper_selectors() -> None:
    token_selector = next(iter(STEP_TOKEN_SCHEMA.schema.values()))
    email_selector = next(iter(STEP_EMAIL_SCHEMA.schema.values()))
    assert token_selector.config.type == "password"
    assert email_selector.config.type == "email"


async def test_token_step_rejects_empty_and_newline_tokens() -> None:
    flow = _make_flow()
    res_empty = await flow.async_step_token({CONF_TOKEN: "   "})
    assert res_empty["type"] == "form"
    assert res_empty["errors"] == {"base": "invalid_auth"}

    res_newline = await flow.async_step_token({CONF_TOKEN: "abc\ndef"})
    assert res_newline["type"] == "form"
    assert res_newline["errors"] == {"base": "invalid_auth"}


async def test_token_step_success_and_error_handling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _ok(self: Any) -> DayBetterUser:
        return DayBetterUser(
            token="tok_valid",
            user_group=42,
            user_name="alice",
            email="alice@example.com",
        )

    monkeypatch.setattr(
        "custom_components.daybetter_p0c6.config_flow.DayBetterApiClient.async_get_app_user",
        _ok,
    )
    flow = _make_flow()
    result = await flow.async_step_token({CONF_TOKEN: "tok_valid"})
    assert result["type"] == "create_entry"
    assert result["data"] == {
        CONF_TOKEN: "tok_valid",
        CONF_USER_GROUP: 42,
        CONF_EMAIL: "alice@example.com",
    }

    async def _boom(self: Any) -> DayBetterUser:
        raise RuntimeError("unexpected crash")

    monkeypatch.setattr(
        "custom_components.daybetter_p0c6.config_flow.DayBetterApiClient.async_get_app_user",
        _boom,
    )
    res_err = await flow.async_step_token({CONF_TOKEN: "tok_valid"})
    assert res_err["errors"] == {"base": "unknown"}


async def test_email_otp_validation_and_missing_email_redirect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    flow = _make_flow()

    # Invalid email rejected before calling API
    res_bad = await flow.async_step_email_otp({CONF_EMAIL: "not-an-email"})
    assert res_bad["errors"] == {"base": "invalid_email"}

    # Calling verify_otp without _email redirects cleanly to email_otp
    res_redirect = await flow.async_step_verify_otp({CONF_OTP_CODE: "123456"})
    assert res_redirect["step_id"] == "email_otp"

    async def _conn_err(self: Any, email: str) -> None:
        raise DayBetterConnectionError("offline")

    monkeypatch.setattr(
        "custom_components.daybetter_p0c6.config_flow.DayBetterApiClient.async_request_email_otp",
        _conn_err,
    )
    res_conn = await flow.async_step_email_otp({CONF_EMAIL: "alice@example.com"})
    assert res_conn["errors"] == {"base": "cannot_connect"}


async def test_reauth_aborts_on_wrong_account_and_updates_matching_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    existing_entry = ConfigEntry(
        data={
            CONF_TOKEN: "old_tok",
            CONF_USER_GROUP: 42,
            CONF_EMAIL: "alice@example.com",
        },
        unique_id="42",
    )

    # Mismatched account (user_group=99 != unique_id="42") MUST abort with wrong_account
    async def _other_user(self: Any) -> DayBetterUser:
        return DayBetterUser(
            token="bob_tok",
            user_group=99,
            user_name="bob",
            email="bob@example.com",
        )

    monkeypatch.setattr(
        "custom_components.daybetter_p0c6.config_flow.DayBetterApiClient.async_get_app_user",
        _other_user,
    )
    flow = _make_flow()
    flow._stub_reauth_entry = existing_entry
    await flow.async_step_reauth(existing_entry.data)

    with pytest.raises(AbortFlow) as exc_info:
        await flow.async_step_token({CONF_TOKEN: "bob_tok"})
    assert exc_info.value.reason == "wrong_account"
    assert existing_entry.data[CONF_TOKEN] == "old_tok"

    # Matching account updates and reloads cleanly
    async def _same_user(self: Any) -> DayBetterUser:
        return DayBetterUser(
            token="new_alice_tok",
            user_group=42,
            user_name="alice",
            email="alice@example.com",
        )

    monkeypatch.setattr(
        "custom_components.daybetter_p0c6.config_flow.DayBetterApiClient.async_get_app_user",
        _same_user,
    )
    res_ok = await flow.async_step_token({CONF_TOKEN: "new_alice_tok"})
    assert res_ok["type"] == "abort"
    assert res_ok["reason"] == "reauth_successful"
    assert existing_entry.data[CONF_TOKEN] == "new_alice_tok"


async def test_verify_otp_auth_error(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _bad_otp(self: Any, email: str, otp: str) -> DayBetterUser:
        raise DayBetterAuthError("wrong code")

    monkeypatch.setattr(
        "custom_components.daybetter_p0c6.config_flow.DayBetterApiClient.async_login_email",
        _bad_otp,
    )
    flow = _make_flow()
    flow._email = "alice@example.com"
    res = await flow.async_step_verify_otp({CONF_OTP_CODE: "000000"})
    assert res["errors"] == {"base": "invalid_auth"}


async def test_strict_token_email_validation_and_token_api_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.daybetter_p0c6.api import DayBetterError

    flow = _make_flow()
    for bad_token in ("abc\x00def", "abc\tdef", "tok\u2603"):
        res = await flow.async_step_token({CONF_TOKEN: bad_token})
        assert res["errors"] == {"base": "invalid_auth"}

    for bad_email in ("a@.", "a@b.", "a@.b", "a@b@c.com"):
        res = await flow.async_step_email_otp({CONF_EMAIL: bad_email})
        assert res["errors"] == {"base": "invalid_email"}

    async def _api_err(self: Any) -> DayBetterUser:
        raise DayBetterError("service busy")

    monkeypatch.setattr(
        "custom_components.daybetter_p0c6.config_flow.DayBetterApiClient.async_get_app_user",
        _api_err,
    )
    res_api = await flow.async_step_token({CONF_TOKEN: "tok_valid"})
    assert res_api["errors"] == {"base": "cannot_connect"}


async def test_reauth_preserves_existing_email_when_user_email_blank(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    existing_entry = ConfigEntry(
        data={
            CONF_TOKEN: "old_tok",
            CONF_USER_GROUP: 42,
            CONF_EMAIL: "alice@example.com",
        },
        unique_id="42",
    )

    async def _blank_email_user(self: Any) -> DayBetterUser:
        return DayBetterUser(token="new_tok", user_group=42, user_name="", email="")

    monkeypatch.setattr(
        "custom_components.daybetter_p0c6.config_flow.DayBetterApiClient.async_get_app_user",
        _blank_email_user,
    )
    flow = _make_flow()
    flow._stub_reauth_entry = existing_entry
    await flow.async_step_reauth(existing_entry.data)
    res = await flow.async_step_token({CONF_TOKEN: "new_tok"})
    assert res["reason"] == "reauth_successful"
    assert existing_entry.data[CONF_EMAIL] == "alice@example.com"


async def test_verify_otp_rejects_oversized_and_non_printable_codes() -> None:
    flow = _make_flow()
    flow._email = "alice@example.com"
    for bad_otp in ("1" * 17, "12\x0034", "123\u2603"):
        res = await flow.async_step_verify_otp({CONF_OTP_CODE: bad_otp})
        assert res["errors"] == {"base": "invalid_auth"}
