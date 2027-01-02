"""OAuth device authorization flow (RFC 8628) for Spotify.

Spotify issues a code, and the user approves it on any device. Meanwhile, this
module polls for the access token. Nothing is persisted.

Spotify enables this flow for each client ID. Other client IDs get an
`unauthorized_client` error.
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

import requests
from pydantic import BaseModel, ConfigDict, SecretStr, TypeAdapter, ValidationError

from mopidy_spotify.oauth.tokens import OAuthErrorResponse, OAuthTokenResponse

if TYPE_CHECKING:
    from collections.abc import Iterable

logger = logging.getLogger(__name__)

AUTHORIZATION_URL = "https://accounts.spotify.com/oauth2/device/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"  # noqa: S105
SLOW_DOWN_INCREMENT = 5  # seconds, from RFC 8628 section 3.5

_TOKEN_RESPONSE_ADAPTER = TypeAdapter(OAuthTokenResponse | OAuthErrorResponse)


class DeviceAuthError(Exception):
    pass


class DeviceAuthorization(BaseModel):
    """A code for the user to approve, and how to poll for the result."""

    model_config = ConfigDict(extra="ignore", strict=True)

    device_code: SecretStr
    user_code: str
    verification_uri: str
    verification_uri_complete: str | None = None
    expires_in: int
    interval: int = 5


def request_authorization(
    session: requests.Session,
    *,
    client_id: str,
    scopes: Iterable[str],
    timeout: int,
) -> DeviceAuthorization:
    """Get a code for the user to approve.

    Raises:
        DeviceAuthError: If Spotify does not issue a code.
    """
    try:
        response = session.post(
            AUTHORIZATION_URL,
            data={"client_id": client_id, "scope": " ".join(scopes)},
            timeout=timeout,
        )
        response.raise_for_status()
        return DeviceAuthorization.model_validate_json(response.content)
    except requests.RequestException as exc:
        msg = f"could not get a device code: {exc}"
        raise DeviceAuthError(msg) from exc
    except ValidationError:
        # The validation error can contain the device code.
        msg = "could not get a device code: invalid response"
        raise DeviceAuthError(msg) from None


def wait_for_token(
    session: requests.Session,
    authorization: DeviceAuthorization,
    *,
    client_id: str,
    timeout: int,
) -> OAuthTokenResponse:
    """Poll until the user approves the code.

    Raises:
        DeviceAuthError: If the user denies the code, or the code expires.
    """
    interval = authorization.interval
    deadline = time.monotonic() + authorization.expires_in

    while time.monotonic() < deadline:
        time.sleep(interval)
        try:
            response = session.post(
                TOKEN_URL,
                data={
                    "client_id": client_id,
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                    "device_code": authorization.device_code.get_secret_value(),
                },
                timeout=timeout,
            )
            result = _TOKEN_RESPONSE_ADAPTER.validate_json(response.content)
        except (requests.RequestException, ValidationError):
            # The user may still approve, so one failed poll is not final.
            continue

        if isinstance(result, OAuthTokenResponse):
            return result

        match result.error:
            case "authorization_pending":
                pass
            case "slow_down":
                interval += SLOW_DOWN_INCREMENT
            case "expired_token":
                break
            case "access_denied":
                msg = "the request was denied"
                raise DeviceAuthError(msg)
            case _:
                logger.warning(
                    "Unexpected error from the Spotify token endpoint: %s", result.error
                )
                raise DeviceAuthError(result.error_description or result.error)

    msg = "the code expired, please try again"
    raise DeviceAuthError(msg)
