from unittest import mock

import pytest
import requests
import responses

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
        requests.Session(),
        client_id="client-id",
        scopes=["streaming", "user-read-private"],
        timeout=10,
    )


def wait_for_token(authorization: device.DeviceAuthorization) -> str:
    token = device.wait_for_token(
        requests.Session(), authorization, client_id="client-id", timeout=10
    )
    return token.access_token.get_secret_value()


def add_token_error(error: str) -> None:
    responses.post(device.TOKEN_URL, json={"error": error}, status=400)


@responses.activate
def test_request_authorization(authorization: device.DeviceAuthorization):
    responses.post(device.AUTHORIZATION_URL, json=DEVICE_RESPONSE)

    assert request_authorization() == authorization
    assert responses.calls[0].request.body == (
        "client_id=client-id&scope=streaming+user-read-private"
    )


@responses.activate
@pytest.mark.parametrize(
    "response",
    [
        {"body": requests.ConnectionError("no network")},
        {"json": {"error": "unauthorized_client"}, "status": 400},
        {"json": {"device_code": "secret-device-code"}},
    ],
)
def test_request_authorization_reports_failure(response: dict):
    responses.post(device.AUTHORIZATION_URL, **response)

    with pytest.raises(
        device.DeviceAuthError, match="could not get a device code"
    ) as exc_info:
        request_authorization()

    assert "secret" not in str(exc_info.value)


@responses.activate
def test_wait_for_token_sends_device_code(authorization: device.DeviceAuthorization):
    responses.post(device.TOKEN_URL, json=TOKEN_RESPONSE)

    assert wait_for_token(authorization) == "secret-token"
    assert responses.calls[0].request.body == (
        "client_id=client-id"
        "&grant_type=urn%3Aietf%3Aparams%3Aoauth%3Agrant-type%3Adevice_code"
        "&device_code=secret-device-code"
    )


@responses.activate
def test_wait_for_token_polls_until_approved(
    authorization: device.DeviceAuthorization, clock: mock.Mock
):
    add_token_error("authorization_pending")
    add_token_error("slow_down")
    responses.post(device.TOKEN_URL, body=requests.ConnectionError())
    responses.post(device.TOKEN_URL, body="<html>", status=502)
    responses.post(device.TOKEN_URL, json=TOKEN_RESPONSE)

    assert wait_for_token(authorization) == "secret-token"
    assert clock.sleep.mock_calls == [mock.call(s) for s in (5, 5, 10, 10, 10)]


@responses.activate
@pytest.mark.parametrize(
    ("error", "expected"),
    [
        ("access_denied", "denied"),
        ("expired_token", "expired"),
        # The last response repeats until the device code expires.
        ("authorization_pending", "expired"),
    ],
)
def test_wait_for_token_reports_missing_approval(
    authorization: device.DeviceAuthorization, error: str, expected: str
):
    add_token_error(error)

    with pytest.raises(device.DeviceAuthError, match=expected):
        wait_for_token(authorization)


@responses.activate
def test_wait_for_token_logs_unexpected_error(
    authorization: device.DeviceAuthorization, caplog: pytest.LogCaptureFixture
):
    responses.post(
        device.TOKEN_URL,
        json={"error": "invalid_request", "error_description": "Went wrong"},
        status=400,
    )

    with pytest.raises(device.DeviceAuthError, match="Went wrong"):
        wait_for_token(authorization)

    assert len(responses.calls) == 1
    assert "Unexpected error" in caplog.text
    assert "invalid_request" in caplog.text
