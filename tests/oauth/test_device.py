from unittest import mock

import httpx
import pytest
from pytest_httpx import HTTPXMock

from mopidy_spotify.oauth import device

DEVICE_RESPONSE = {
    "device_code": "secret-device-code",
    "user_code": "ABCDEF",
    "verification_uri": "https://spotify.com/pair",
    "verification_uri_complete": "https://spotify.com/pair?code=ABCDEF",
    "expires_in": 3599,
    "interval": 5,
}
TOKEN_RESPONSE = {
    "access_token": "secret-token",
    "token_type": "Bearer",
    "expires_in": 3600,
    "scope": "streaming",
}


@pytest.fixture(autouse=True)
def clock():
    """Advance the monotonic clock only when the code sleeps."""
    now = 0.0

    def sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    with mock.patch.object(device, "time") as time:
        time.monotonic.side_effect = lambda: now
        time.sleep.side_effect = sleep
        yield time


@pytest.fixture
def authorization() -> device.DeviceAuthorization:
    return device.DeviceAuthorization.model_validate(DEVICE_RESPONSE)


def request_authorization() -> device.DeviceAuthorization:
    return device.request_authorization(
        httpx.Client(),
        client_id="client-id",
        scopes=["streaming", "user-read-private"],
        timeout=10,
    )


def wait_for_token(authorization: device.DeviceAuthorization) -> str:
    token = device.wait_for_token(
        httpx.Client(), authorization, client_id="client-id", timeout=10
    )
    return token.access_token.get_secret_value()


def add_token_error(
    httpx_mock: HTTPXMock, error: str, *, is_reusable: bool = False
) -> None:
    httpx_mock.add_response(
        method="POST",
        url=device.TOKEN_URL,
        json={"error": error},
        status_code=400,
        is_reusable=is_reusable,
    )


def test_request_authorization(
    httpx_mock: HTTPXMock, authorization: device.DeviceAuthorization
):
    httpx_mock.add_response(
        method="POST", url=device.AUTHORIZATION_URL, json=DEVICE_RESPONSE
    )

    assert request_authorization() == authorization
    assert httpx_mock.get_requests()[0].content == (
        b"client_id=client-id&scope=streaming+user-read-private"
    )


@pytest.mark.parametrize(
    "response",
    [
        {"json": {"error": "unauthorized_client"}, "status_code": 400},
        {"json": {"device_code": "secret-device-code"}},
    ],
)
def test_request_authorization_reports_bad_response(
    httpx_mock: HTTPXMock, response: dict
):
    httpx_mock.add_response(method="POST", url=device.AUTHORIZATION_URL, **response)

    with pytest.raises(
        device.DeviceAuthError, match="could not get a device code"
    ) as exc_info:
        request_authorization()

    assert "secret" not in str(exc_info.value)


def test_request_authorization_reports_network_failure(httpx_mock: HTTPXMock):
    httpx_mock.add_exception(httpx.ConnectError("no network"))

    with pytest.raises(
        device.DeviceAuthError, match="could not get a device code: no network"
    ):
        request_authorization()


def test_wait_for_token_sends_device_code(
    httpx_mock: HTTPXMock, authorization: device.DeviceAuthorization
):
    httpx_mock.add_response(method="POST", url=device.TOKEN_URL, json=TOKEN_RESPONSE)

    assert wait_for_token(authorization) == "secret-token"
    assert httpx_mock.get_requests()[0].content == (
        b"client_id=client-id"
        b"&grant_type=urn%3Aietf%3Aparams%3Aoauth%3Agrant-type%3Adevice_code"
        b"&device_code=secret-device-code"
    )


def test_wait_for_token_polls_until_approved(
    httpx_mock: HTTPXMock, authorization: device.DeviceAuthorization, clock: mock.Mock
):
    add_token_error(httpx_mock, "authorization_pending")
    add_token_error(httpx_mock, "slow_down")
    httpx_mock.add_exception(httpx.ConnectError(""), url=device.TOKEN_URL)
    httpx_mock.add_response(
        method="POST", url=device.TOKEN_URL, text="<html>", status_code=502
    )
    httpx_mock.add_response(method="POST", url=device.TOKEN_URL, json=TOKEN_RESPONSE)

    assert wait_for_token(authorization) == "secret-token"
    assert clock.sleep.mock_calls == [mock.call(s) for s in (5, 5, 10, 10, 10)]


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        ("access_denied", "denied"),
        ("expired_token", "expired"),
        # The response repeats until the device code expires.
        ("authorization_pending", "expired"),
    ],
)
def test_wait_for_token_reports_missing_approval(
    httpx_mock: HTTPXMock,
    authorization: device.DeviceAuthorization,
    error: str,
    expected: str,
):
    add_token_error(httpx_mock, error, is_reusable=True)

    with pytest.raises(device.DeviceAuthError, match=expected):
        wait_for_token(authorization)


def test_wait_for_token_logs_unexpected_error(
    httpx_mock: HTTPXMock,
    authorization: device.DeviceAuthorization,
    caplog: pytest.LogCaptureFixture,
):
    httpx_mock.add_response(
        method="POST",
        url=device.TOKEN_URL,
        json={"error": "invalid_request", "error_description": "Went wrong"},
        status_code=400,
    )

    with pytest.raises(device.DeviceAuthError, match="Went wrong"):
        wait_for_token(authorization)

    assert len(httpx_mock.get_requests()) == 1
    assert "Unexpected error" in caplog.text
    assert "invalid_request" in caplog.text
