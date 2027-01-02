import base64
import json
import urllib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest import mock

import httpx
import pytest
from mopidy.types import Uri
from pydantic import SecretStr
from pytest_httpx import HTTPXMock

import mopidy_spotify
from mopidy_spotify import web
from mopidy_spotify._ext import keyring as keyring_ext
from mopidy_spotify.oauth import pkce, providers, state
from mopidy_spotify.oauth import store as auth_store
from mopidy_spotify.oauth.source import SpotifyAccessTokenSource
from mopidy_spotify.oauth.tokens import TokenExchange, TokenRequest


def _spotify_client(
    *,
    client_id: str | None,
    client_secret: str | None,
    auth_state_path: Path | None = None,
    proxy_config: Any = None,
) -> web.SpotifyOAuthClient:
    return web.SpotifyOAuthClient(
        token_source=SpotifyAccessTokenSource(
            pkce=providers.PkceProvider(),
            bridge=providers.BridgeProvider(client_id, client_secret),
            auth_store=(
                auth_store.Store(auth_state_path)
                if auth_state_path is not None
                else None
            ),
        ),
        proxy_config=proxy_config,
    )


@pytest.fixture
def oauth_client(config: dict[str, Any]) -> web.OAuthClient:
    return _spotify_client(
        client_id=config["spotify"]["client_id"],
        client_secret=config["spotify"]["client_secret"],
        proxy_config=None,
    )


@pytest.fixture
def refresh_token_oauth_client(
    config: dict[str, Any], tmp_path: Path
) -> tuple[web.SpotifyOAuthClient, Path]:
    refresh_token_path = tmp_path / "auth.json"
    refresh_token_path.write_text(
        json.dumps(
            {
                "version": 1,
                "mode": "pkce",
                "state": "authorized",
                "refresh_token": {
                    "storage": "inline",
                    "value": "refresh-token-1",
                },
            }
        )
    )
    client = _spotify_client(
        client_id=config["spotify"]["client_id"],
        client_secret=config["spotify"]["client_secret"],
        proxy_config=None,
        auth_state_path=refresh_token_path,
    )
    return client, refresh_token_path


@pytest.fixture
def mock_time():
    patcher = mock.patch.object(web.time, "time")
    mock_time = patcher.start()
    yield mock_time
    patcher.stop()


@pytest.fixture
def mock_now():
    patcher = mock.patch("mopidy_spotify.web.datetime")
    mock_datetime = patcher.start()
    mock_datetime.now = mock.Mock()
    mock_datetime.side_effect = lambda *args, **kw: datetime(*args, **kw, tzinfo=UTC)
    yield mock_datetime.now
    patcher.stop()


@pytest.fixture
def skip_refresh_token():
    patcher = mock.patch.object(
        web.OAuthClient, "_should_refresh_token", return_value=False
    )
    yield patcher.start()
    patcher.stop()


def test_should_refresh_token_requires_lock(oauth_client: web.OAuthClient):
    with pytest.raises(web.OAuthTokenRefreshError):
        oauth_client._should_refresh_token()


def test_refresh_token_requires_lock(oauth_client: web.OAuthClient):
    with pytest.raises(web.OAuthTokenRefreshError):
        oauth_client._refresh_token()


def test_initial_refresh_token(oauth_client: web.OAuthClient):
    with oauth_client._refresh_mutex:
        assert oauth_client._should_refresh_token()


def test_expired_refresh_token(oauth_client: web.OAuthClient, mock_time: mock.Mock):
    oauth_client._expires = 1060
    mock_time.return_value = 1001
    with oauth_client._refresh_mutex:
        assert oauth_client._should_refresh_token()


def test_still_valid_refresh_token(oauth_client: web.OAuthClient, mock_time: mock.Mock):
    oauth_client._expires = 1060
    mock_time.return_value = 1000
    with oauth_client._refresh_mutex:
        assert not oauth_client._should_refresh_token()


def test_token_returns_refreshed_access_token(
    httpx_mock: HTTPXMock,
    web_oauth_mock: dict[str, Any],
    oauth_client: web.OAuthClient,
):
    httpx_mock.add_response(
        method="POST",
        url="https://auth.mopidy.com/spotify/token",
        json=web_oauth_mock,
    )

    assert oauth_client.token() == "NgCXRK...MzYjw"
    assert isinstance(oauth_client._access_token, SecretStr)


def test_token_returns_none_when_refresh_fails(
    httpx_mock: HTTPXMock,
    oauth_client: web.OAuthClient,
    caplog: pytest.LogCaptureFixture,
):
    httpx_mock.add_response(
        method="POST",
        url="https://auth.mopidy.com/spotify/token",
        json={"error": "invalid_client", "error_description": "Client not known"},
        status_code=401,
    )

    assert oauth_client.token() is None
    assert "OAuth token refresh failed: Client not known" in caplog.text


def test_parse_token_refresh_response_preserves_zero_expiry():
    response = web._parse_token_refresh_response(
        web.WebResponse(
            None,
            {
                "access_token": "access-token",
                "token_type": "Bearer",
                "expires_in": 0,
            },
        )
    )

    assert isinstance(response, web.OAuthTokenResponse)
    assert response.expires_in == 0


def test_token_refresh_response_redacts_tokens():
    access_token = "access-token-secret"  # noqa: S105
    refresh_token = "refresh-token-secret"  # noqa: S105
    response = web.OAuthTokenResponse(
        access_token=access_token,
        token_type="Bearer",  # noqa: S106
        refresh_token=refresh_token,
    )

    assert access_token not in repr(response)
    assert refresh_token not in repr(response)


def test_web_response_redacts_tokens_in_trace_and_repr(
    caplog: pytest.LogCaptureFixture,
):
    access_token = "access-token-must-not-leak"  # noqa: S105
    refresh_token = "refresh-token-must-not-leak"  # noqa: S105
    caplog.set_level(mopidy_spotify.utils.TRACE, logger="mopidy_spotify.web")

    response = web.WebResponse(
        None,
        {"access_token": access_token, "refresh_token": refresh_token},
    )

    assert response["access_token"] == access_token
    assert response["refresh_token"] == refresh_token
    for text in (repr(response), repr([response]), str(response), caplog.text):
        assert access_token not in text
        assert refresh_token not in text


def test_parse_token_refresh_error_response():
    response = web._parse_token_refresh_response(
        web.WebResponse(
            None,
            {
                "error": "invalid_grant",
                "error_description": "Refresh token expired",
            },
        )
    )

    assert response == web.OAuthErrorResponse(
        error="invalid_grant",
        error_description="Refresh token expired",
    )


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"access_token": ""},
        {"access_token": "access-token", "token_type": 1},
    ],
)
def test_parse_token_refresh_response_rejects_invalid_payload(data: dict[str, Any]):
    with pytest.raises(web.OAuthTokenRefreshError):
        web._parse_token_refresh_response(web.WebResponse(None, data))


def test_parse_token_refresh_response_rejects_empty_access_token():
    with pytest.raises(web.OAuthTokenRefreshError, match="missing access_token"):
        web._parse_token_refresh_response(
            web.WebResponse(
                None,
                {"access_token": "", "token_type": "Bearer"},
            )
        )


def test_parse_token_refresh_response_rejects_mixed_success_and_error():
    with pytest.raises(web.OAuthTokenRefreshError, match="invalid token response"):
        web._parse_token_refresh_response(
            web.WebResponse(
                None,
                {
                    "access_token": "access-token",
                    "token_type": "Bearer",
                    "error": "invalid_grant",
                },
            )
        )


def test_parse_token_refresh_response_sanitizes_validation_error(
    caplog: pytest.LogCaptureFixture,
):
    access_token = "access-token-must-not-leak"  # noqa: S105
    refresh_token = "refresh-token-must-not-leak"  # noqa: S105
    caplog.set_level("DEBUG", logger="mopidy_spotify.web")

    with pytest.raises(web.OAuthTokenRefreshError) as exc_info:
        web._parse_token_refresh_response(
            web.WebResponse(
                None,
                {
                    "access_token": access_token,
                    "token_type": 1,
                    "refresh_token": refresh_token,
                },
            )
        )

    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    assert access_token not in caplog.text
    assert refresh_token not in caplog.text
    assert "string_type" in caplog.text


def test_user_agent(oauth_client: web.OAuthClient):
    assert oauth_client._client.headers["user-agent"].startswith(
        f"mopidy-spotify/{mopidy_spotify.__version__}"
    )


def test_generic_oauth_client_exchanges_token_from_injected_source(
    httpx_mock: HTTPXMock,
):
    httpx_mock.add_response(
        method="POST",
        url="https://example.com/token",
        json={"access_token": "other-provider-token", "token_type": "Bearer"},
    )

    def refresh(exchange: TokenExchange) -> web.OAuthTokenResponse:
        token, status = exchange(TokenRequest("https://example.com/token", data={}))
        assert status == 200
        assert isinstance(token, web.OAuthTokenResponse)
        return token

    source = mock.Mock()
    source.refresh.side_effect = refresh
    client = web.OAuthClient(base_url="https://example.com", token_source=source)

    assert client.token() == "other-provider-token"
    assert client._headers["Authorization"] == "Bearer other-provider-token"
    source.refresh.assert_called_once()


def test_spotify_oauth_client_requires_refresh_provider_without_credentials(
    httpx_mock: HTTPXMock,
    caplog: pytest.LogCaptureFixture,
):
    client = _spotify_client(
        client_id=None,
        client_secret=None,
        proxy_config=None,
    )

    assert client.token() is None
    assert not httpx_mock.get_requests()
    assert "No refresh provider available" in caplog.text


def test_spotify_oauth_client_supports_bridge_without_auth_state_file(
    httpx_mock: HTTPXMock,
    config: dict[str, Any],
):
    client = _spotify_client(
        client_id=config["spotify"]["client_id"],
        client_secret=config["spotify"]["client_secret"],
        proxy_config=None,
    )
    httpx_mock.add_response(
        method="POST",
        url=web.BRIDGE_REFRESH_URL,
        json={
            "access_token": "access-token-1",
            "token_type": "Bearer",
            "expires_in": 3600,
        },
    )

    assert client.token() == "access-token-1"


def test_spotify_oauth_client_uses_pkce_refresh_request_when_present(
    httpx_mock: HTTPXMock, config: dict[str, Any], tmp_path: Path
):
    refresh_token_path = tmp_path / "auth.json"
    refresh_token_path.write_text(
        json.dumps(
            {
                "version": 1,
                "mode": "pkce",
                "state": "authorized",
                "refresh_token": {
                    "storage": "inline",
                    "value": "refresh-token-123",
                },
            }
        ),
        encoding="utf-8",
    )

    client = _spotify_client(
        client_id=config["spotify"]["client_id"],
        client_secret=config["spotify"]["client_secret"],
        auth_state_path=refresh_token_path,
        proxy_config=None,
    )
    httpx_mock.add_response(
        method="POST",
        url=web.SPOTIFY_REFRESH_URL,
        json={"access_token": "access-token", "token_type": "Bearer"},
    )

    assert client.token() == "access-token"
    request = httpx_mock.get_requests()[0]
    assert request.url == web.SPOTIFY_REFRESH_URL
    assert "Authorization" not in request.headers
    assert urllib.parse.parse_qs(request.content.decode()) == {
        "client_id": [pkce.CLIENT_ID],
        "grant_type": ["refresh_token"],
        "refresh_token": ["refresh-token-123"],
    }


@pytest.mark.parametrize(
    ("mode", "authorization_state"),
    [("bridge", "configured"), ("pkce", "cleared")],
)
def test_spotify_oauth_client_uses_bridge_for_non_authorized_state(
    httpx_mock: HTTPXMock,
    config: dict[str, Any],
    tmp_path: Path,
    mode: str,
    authorization_state: str,
):
    refresh_token_path = tmp_path / "auth.json"
    refresh_token_path.write_text(
        json.dumps({"version": 1, "mode": mode, "state": authorization_state}),
        encoding="utf-8",
    )

    client = _spotify_client(
        client_id=config["spotify"]["client_id"],
        client_secret=config["spotify"]["client_secret"],
        auth_state_path=refresh_token_path,
        proxy_config=None,
    )
    httpx_mock.add_response(
        method="POST",
        url=web.BRIDGE_REFRESH_URL,
        json={"access_token": "access-token", "token_type": "Bearer"},
    )

    assert client.token() == "access-token"
    request = httpx_mock.get_requests()[0]
    assert request.url == web.BRIDGE_REFRESH_URL
    assert urllib.parse.parse_qs(request.content.decode()) == {
        "grant_type": ["client_credentials"]
    }
    credentials = (
        f"{config['spotify']['client_id']}:{config['spotify']['client_secret']}"
    )
    expected = base64.b64encode(credentials.encode()).decode()
    assert request.headers["Authorization"] == f"Basic {expected}"


def test_spotify_oauth_client_falls_back_to_auth_proxy_after_auth_json_removed(
    httpx_mock: HTTPXMock,
    config: dict[str, Any],
    tmp_path: Path,
    mock_time: mock.Mock,
    web_track_mock: dict[str, Any],
):
    refresh_token_path = tmp_path / "auth.json"
    refresh_token_path.write_text("stub")
    client = _spotify_client(
        client_id=config["spotify"]["client_id"],
        client_secret=config["spotify"]["client_secret"],
        auth_state_path=refresh_token_path,
        proxy_config=None,
    )
    refresh_token_path.unlink()
    httpx_mock.add_response(
        method="POST",
        url="https://auth.mopidy.com/spotify/token",
        json={
            "access_token": "access-token-2",
            "token_type": "Bearer",
            "expires_in": 3600,
        },
        match_content=urllib.parse.urlencode(
            {"grant_type": "client_credentials"}
        ).encode(),
    )
    httpx_mock.add_response(
        method="GET",
        url="https://api.spotify.com/v1/tracks/abc",
        json=web_track_mock,
    )
    mock_time.return_value = 1000

    result = client.get("tracks/abc")

    assert result["uri"] == "spotify:track:abc"
    assert len(httpx_mock.get_requests()) == 2
    assert httpx_mock.get_requests()[0].url == "https://auth.mopidy.com/spotify/token"


def test_get_does_not_store_refresh_token_for_bridge_auth_state(
    httpx_mock: HTTPXMock,
    config: dict[str, Any],
    tmp_path: Path,
    mock_time: mock.Mock,
    web_track_mock: dict[str, Any],
):
    refresh_token_path = tmp_path / "auth.json"
    refresh_token_path.write_text(
        json.dumps({"version": 1, "mode": "bridge", "state": "configured"}),
        encoding="utf-8",
    )
    client = _spotify_client(
        client_id=config["spotify"]["client_id"],
        client_secret=config["spotify"]["client_secret"],
        auth_state_path=refresh_token_path,
        proxy_config=None,
    )
    httpx_mock.add_response(
        method="POST",
        url="https://auth.mopidy.com/spotify/token",
        json={
            "access_token": "access-token-2",
            "refresh_token": "refresh-token-should-be-ignored",
            "token_type": "Bearer",
            "expires_in": 3600,
        },
        match_content=urllib.parse.urlencode(
            {"grant_type": "client_credentials"}
        ).encode(),
    )
    httpx_mock.add_response(
        method="GET",
        url="https://api.spotify.com/v1/tracks/abc",
        json=web_track_mock,
    )
    mock_time.return_value = 1000

    result = client.get("tracks/abc")

    assert result["uri"] == "spotify:track:abc"
    assert json.loads(refresh_token_path.read_text(encoding="utf-8")) == {
        "version": 1,
        "mode": "bridge",
        "state": "configured",
    }


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (None, 0),
        ("", 0),
        ("1", 1),
        ("-1", 0),
        (" 2 ", 2),
        (" 2 foo", 0),
        ("2 9", 0),
        ("foo", 0),
        ("Wed, 07 Dec 2022 11:24:16", 0),
        ("Wed, 07 Dec 2022 11:29:16", 110),
        ("Wed, 77 Dec 2022 11:29:16", 0),
        ("foobar", 0),
    ],
)
def test_parse_retry_after(
    oauth_client: web.OAuthClient,
    mock_now: mock.Mock,
    header: str | None,
    expected: int,
):
    mock_now.return_value = datetime(2022, 12, 7, 11, 27, 26, 0, tzinfo=UTC)
    mock_response = mock.Mock(headers={"Retry-After": header})
    result = oauth_client._parse_retry_after(mock_response)

    assert result == expected


def test_request_exception(
    httpx_mock: HTTPXMock,
    oauth_client: web.OAuthClient,
    caplog: pytest.LogCaptureFixture,
):
    httpx_mock.add_exception(
        httpx.ConnectError("foo"),
        method="POST",
        url="https://auth.mopidy.com/spotify/token",
    )
    oauth_client._number_of_retries = 1

    result = oauth_client.get("tracks/abc")

    assert result == {}
    assert "Fetching https://auth.mopidy.com/spotify/token failed: foo" in caplog.text


def test_get_uses_new_access_token(
    httpx_mock: HTTPXMock,
    web_oauth_mock: dict[str, Any],
    web_track_mock: dict[str, Any],
    mock_time: mock.Mock,
    oauth_client: web.OAuthClient,
):
    httpx_mock.add_response(
        method="POST",
        url="https://auth.mopidy.com/spotify/token",
        json=web_oauth_mock,
    )
    httpx_mock.add_response(
        method="GET",
        url="https://api.spotify.com/v1/tracks/abc",
        json=web_track_mock,
    )
    mock_time.return_value = 1000

    result = oauth_client.get("tracks/abc")

    assert len(httpx_mock.get_requests()) == 2
    assert httpx_mock.get_requests()[0].url == "https://auth.mopidy.com/spotify/token"
    assert httpx_mock.get_requests()[1].url == "https://api.spotify.com/v1/tracks/abc"
    assert (
        httpx_mock.get_requests()[1].headers["Authorization"] == "Bearer NgCXRK...MzYjw"
    )

    assert oauth_client._headers["Authorization"] == "Bearer NgCXRK...MzYjw"
    assert oauth_client._expires == 4600

    assert result["uri"] == "spotify:track:abc"


def test_get_uses_existing_access_token(
    httpx_mock: HTTPXMock,
    web_track_mock: dict[str, Any],
    mock_time: mock.Mock,
    oauth_client: web.OAuthClient,
):
    httpx_mock.add_response(
        method="GET",
        url="https://api.spotify.com/v1/tracks/abc",
        json=web_track_mock,
    )
    mock_time.return_value = -1000

    oauth_client._headers["Authorization"] = "Bearer 01234...abcde"

    result = oauth_client.get("tracks/abc")

    assert len(httpx_mock.get_requests()) == 1
    assert httpx_mock.get_requests()[0].url == "https://api.spotify.com/v1/tracks/abc"
    assert (
        httpx_mock.get_requests()[0].headers["Authorization"] == "Bearer 01234...abcde"
    )

    assert oauth_client._headers["Authorization"] == "Bearer 01234...abcde"
    assert result["uri"] == "spotify:track:abc"


def test_get_uses_stored_refresh_token(
    httpx_mock: HTTPXMock,
    web_track_mock: dict[str, Any],
    mock_time: mock.Mock,
    refresh_token_oauth_client: tuple[web.OAuthClient, Path],
):
    oauth_client, refresh_token_path = refresh_token_oauth_client
    httpx_mock.add_response(
        method="POST",
        url="https://accounts.spotify.com/api/token",
        json={
            "access_token": "access-token-2",
            "refresh_token": "refresh-token-2",
            "token_type": "Bearer",
            "expires_in": 3600,
        },
        match_content=urllib.parse.urlencode(
            {
                "client_id": pkce.CLIENT_ID,
                "grant_type": "refresh_token",
                "refresh_token": "refresh-token-1",
            }
        ).encode(),
    )
    httpx_mock.add_response(
        method="GET",
        url="https://api.spotify.com/v1/tracks/abc",
        json=web_track_mock,
    )
    mock_time.return_value = 1000

    result = oauth_client.get("tracks/abc")

    assert len(httpx_mock.get_requests()) == 2
    assert (
        httpx_mock.get_requests()[1].headers["Authorization"] == "Bearer access-token-2"
    )
    assert json.loads(refresh_token_path.read_text()) == {
        "version": 1,
        "mode": "pkce",
        "state": "authorized",
        "refresh_token": {
            "storage": "inline",
            "value": "refresh-token-2",
        },
    }
    assert result["uri"] == "spotify:track:abc"


def test_get_rotates_keyring_refresh_token(
    httpx_mock: HTTPXMock,
    config: dict[str, Any],
    tmp_path: Path,
):
    path = tmp_path / "auth.json"
    keyring = keyring_ext.memory()
    keyring.save("original-id", "refresh-token-1")
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "mode": "pkce",
                "state": "authorized",
                "refresh_token": {
                    "storage": "keyring",
                    "service": "mopidy-spotify",
                    "username": "original-id",
                },
            }
        )
    )
    httpx_mock.add_response(
        method="POST",
        url=web.SPOTIFY_REFRESH_URL,
        json={
            "access_token": "access-token",
            "refresh_token": "refresh-token-2",
            "token_type": "Bearer",
            "expires_in": 3600,
        },
    )

    with mock.patch.object(keyring_ext, "system", return_value=keyring):
        client = _spotify_client(
            client_id=config["spotify"]["client_id"],
            client_secret=config["spotify"]["client_secret"],
            auth_state_path=path,
        )
        assert client.token() == "access-token"

    manifest = json.loads(path.read_text())
    username = manifest["refresh_token"]["username"]
    assert username != "original-id"
    assert keyring.values == {username: "refresh-token-2"}


def test_pkce_refresh_rejects_wrong_token_type(
    httpx_mock: HTTPXMock,
    refresh_token_oauth_client: tuple[web.SpotifyOAuthClient, Path],
):
    client, refresh_token_path = refresh_token_oauth_client
    original = refresh_token_path.read_text(encoding="utf-8")
    httpx_mock.add_response(
        method="POST",
        url=web.SPOTIFY_REFRESH_URL,
        json={
            "access_token": "access-token-2",
            "token_type": "MAC",
            "expires_in": 3600,
        },
    )

    assert client.token() is None
    assert "Authorization" not in client._headers
    assert refresh_token_path.read_text(encoding="utf-8") == original


def test_pkce_refresh_rejects_token_body_with_error_status(
    httpx_mock: HTTPXMock,
    refresh_token_oauth_client: tuple[web.SpotifyOAuthClient, Path],
):
    client, refresh_token_path = refresh_token_oauth_client
    original = refresh_token_path.read_text(encoding="utf-8")
    httpx_mock.add_response(
        method="POST",
        url=web.SPOTIFY_REFRESH_URL,
        json={
            "access_token": "access-token-from-error",
            "refresh_token": "refresh-token-from-error",
            "token_type": "Bearer",
        },
        status_code=400,
    )

    assert client.token() is None
    assert "Authorization" not in client._headers
    assert refresh_token_path.read_text(encoding="utf-8") == original


def test_pkce_refresh_preserves_zero_expiry(
    httpx_mock: HTTPXMock,
    mock_time: mock.Mock,
    refresh_token_oauth_client: tuple[web.SpotifyOAuthClient, Path],
):
    client, _ = refresh_token_oauth_client
    mock_time.return_value = 1000
    httpx_mock.add_response(
        method="POST",
        url=web.SPOTIFY_REFRESH_URL,
        json={
            "access_token": "access-token-2",
            "token_type": "Bearer",
            "expires_in": 0,
        },
    )

    assert client.token() == "access-token-2"
    assert client._expires == 1000
    with client._refresh_mutex:
        assert client._should_refresh_token()


def test_pkce_refresh_success_does_not_overwrite_newer_authorization(
    httpx_mock: HTTPXMock,
    refresh_token_oauth_client: tuple[web.SpotifyOAuthClient, Path],
):
    client, refresh_token_path = refresh_token_oauth_client
    store = auth_store.Store(refresh_token_path)
    replacement = state.PkceAuthorized(refresh_token=SecretStr("refresh-token-new"))

    def authorize_during_refresh(_: httpx.Request):
        store.persist_pkce_authorization(replacement.refresh_token)
        return httpx.Response(
            200,
            json={
                "access_token": "access-token-old",
                "refresh_token": "refresh-token-rotated",
                "token_type": "Bearer",
                "expires_in": 3600,
            },
        )

    httpx_mock.add_callback(
        method="POST",
        url=web.SPOTIFY_REFRESH_URL,
        callback=authorize_during_refresh,
    )

    assert client.token() is None
    assert "Authorization" not in client._headers
    snapshot = store.load()
    assert snapshot is not None
    assert snapshot.state == replacement


def test_pkce_refresh_error_does_not_overwrite_newer_authorization(
    httpx_mock: HTTPXMock,
    refresh_token_oauth_client: tuple[web.SpotifyOAuthClient, Path],
):
    client, refresh_token_path = refresh_token_oauth_client
    store = auth_store.Store(refresh_token_path)
    replacement = state.PkceAuthorized(refresh_token=SecretStr("refresh-token-new"))

    def authorize_during_refresh(_: httpx.Request):
        store.persist_pkce_authorization(replacement.refresh_token)
        return httpx.Response(
            400,
            json={
                "error": "invalid_grant",
                "error_description": "Old refresh token expired",
            },
        )

    httpx_mock.add_callback(
        method="POST",
        url=web.SPOTIFY_REFRESH_URL,
        callback=authorize_during_refresh,
    )

    assert client.token() is None
    snapshot = store.load()
    assert snapshot is not None
    assert snapshot.state == replacement


def test_pkce_refresh_does_not_cache_token_when_persistence_fails(
    httpx_mock: HTTPXMock,
    refresh_token_oauth_client: tuple[web.SpotifyOAuthClient, Path],
):
    client, _ = refresh_token_oauth_client
    httpx_mock.add_response(
        method="POST",
        url=web.SPOTIFY_REFRESH_URL,
        json={
            "access_token": "access-token-2",
            "refresh_token": "refresh-token-2",
            "token_type": "Bearer",
            "expires_in": 3600,
        },
    )

    with mock.patch.object(
        client._token_source._store,
        "compare_and_set",
        side_effect=auth_store.Error,
    ):
        assert client.token() is None

    assert "Authorization" not in client._headers


def test_get_clears_expired_refresh_token_and_fails_fast(
    httpx_mock: HTTPXMock,
    mock_time: mock.Mock,
    refresh_token_oauth_client: tuple[web.OAuthClient, Path],
    caplog: pytest.LogCaptureFixture,
):
    oauth_client, refresh_token_path = refresh_token_oauth_client
    httpx_mock.add_response(
        method="POST",
        url="https://accounts.spotify.com/api/token",
        json={
            "error": "invalid_grant",
            "error_description": "Refresh token expired",
        },
        status_code=400,
    )
    mock_time.return_value = 1000

    first_result = oauth_client.get("tracks/abc")
    second_result = oauth_client.get("tracks/abc")

    assert first_result == {}
    assert second_result == {}
    assert len(httpx_mock.get_requests()) == 1
    assert json.loads(refresh_token_path.read_text()) == {
        "version": 1,
        "mode": "pkce",
        "state": "permanent_error",
        "error_code": "invalid_grant",
        "error_description": "Refresh token expired",
    }
    assert "Run `mopidy spotify auth webapi` to reauthorize" in caplog.text


def test_get_keeps_refresh_token_on_transient_refresh_failure(
    httpx_mock: HTTPXMock,
    config: dict[str, Any],
    tmp_path: Path,
    mock_time: mock.Mock,
):
    refresh_token_path = tmp_path / "auth.json"
    refresh_token_path.write_text(
        json.dumps(
            {
                "version": 1,
                "mode": "pkce",
                "state": "authorized",
                "refresh_token": {
                    "storage": "inline",
                    "value": "refresh-token-1",
                },
            }
        ),
        encoding="utf-8",
    )
    oauth_client = _spotify_client(
        client_id=config["spotify"]["client_id"],
        client_secret=config["spotify"]["client_secret"],
        proxy_config=None,
        auth_state_path=refresh_token_path,
    )
    oauth_client._number_of_retries = 1
    httpx_mock.add_response(
        method="POST",
        url="https://accounts.spotify.com/api/token",
        json={"error": "temporarily_unavailable"},
        status_code=500,
    )
    httpx_mock.add_response(
        method="POST",
        url="https://accounts.spotify.com/api/token",
        json={"error": "temporarily_unavailable"},
        status_code=500,
    )
    mock_time.return_value = 1000

    first_result = oauth_client.get("tracks/abc")
    second_result = oauth_client.get("tracks/abc")

    assert first_result == {}
    assert second_result == {}
    assert len(httpx_mock.get_requests()) == 2
    assert refresh_token_path.exists()


def test_get_fails_fast_when_auth_json_is_permanent_error(
    httpx_mock: HTTPXMock,
    config: dict[str, Any],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
):
    refresh_token_path = tmp_path / "auth.json"
    refresh_token_path.write_text(
        json.dumps(
            {
                "version": 1,
                "mode": "pkce",
                "state": "permanent_error",
                "error_code": "invalid_grant",
                "error_description": "Refresh token expired",
            }
        ),
        encoding="utf-8",
    )
    client = _spotify_client(
        client_id=config["spotify"]["client_id"],
        client_secret=config["spotify"]["client_secret"],
        proxy_config=None,
        auth_state_path=refresh_token_path,
    )

    result = client.get("tracks/abc")

    assert result == {}
    assert len(httpx_mock.get_requests()) == 0
    assert "OAuth token refresh failed" in caplog.text
    assert "Refresh token expired" in caplog.text


def test_get_recovers_after_reauthorizing_with_new_auth_json(
    httpx_mock: HTTPXMock,
    web_track_mock: dict[str, Any],
    mock_time: mock.Mock,
    refresh_token_oauth_client: tuple[web.OAuthClient, Path],
):
    oauth_client, refresh_token_path = refresh_token_oauth_client
    httpx_mock.add_response(
        method="POST",
        url="https://accounts.spotify.com/api/token",
        json={
            "error": "invalid_grant",
            "error_description": "Refresh token expired",
        },
        status_code=400,
    )
    mock_time.return_value = 1000

    first_result = oauth_client.get("tracks/abc")

    refresh_token_path.write_text(
        json.dumps(
            {
                "version": 1,
                "mode": "pkce",
                "state": "authorized",
                "refresh_token": {
                    "storage": "inline",
                    "value": "refresh-token-2",
                },
            }
        ),
        encoding="utf-8",
    )
    httpx_mock.add_response(
        method="POST",
        url="https://accounts.spotify.com/api/token",
        json={
            "access_token": "access-token-2",
            "refresh_token": "refresh-token-3",
            "token_type": "Bearer",
            "expires_in": 3600,
        },
        match_content=urllib.parse.urlencode(
            {
                "client_id": pkce.CLIENT_ID,
                "grant_type": "refresh_token",
                "refresh_token": "refresh-token-2",
            }
        ).encode(),
    )
    httpx_mock.add_response(
        method="GET",
        url="https://api.spotify.com/v1/tracks/abc",
        json=web_track_mock,
    )

    second_result = oauth_client.get("tracks/abc")

    assert first_result == {}
    assert second_result["uri"] == "spotify:track:abc"
    assert len(httpx_mock.get_requests()) == 3
    assert json.loads(refresh_token_path.read_text()) == {
        "version": 1,
        "mode": "pkce",
        "state": "authorized",
        "refresh_token": {
            "storage": "inline",
            "value": "refresh-token-3",
        },
    }


@pytest.mark.parametrize(
    "contents",
    [
        "{",
        json.dumps({"version": 2, "refresh_token": "refresh-token-1"}),
        json.dumps({"version": 1, "refresh_token": "refresh-token-1"}),
        json.dumps({"version": 1}),
        json.dumps({"version": 1, "refresh_token": "refresh-token-1", "extra": 1}),
    ],
)
def test_get_fails_fast_when_auth_json_is_invalid(
    httpx_mock: HTTPXMock,
    config: dict[str, Any],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    contents: str,
):
    refresh_token_path = tmp_path / "auth.json"
    refresh_token_path.write_text(contents, encoding="utf-8")
    client = _spotify_client(
        client_id=config["spotify"]["client_id"],
        client_secret=config["spotify"]["client_secret"],
        proxy_config=None,
        auth_state_path=refresh_token_path,
    )

    result = client.get("tracks/abc")

    assert result == {}
    assert len(httpx_mock.get_requests()) == 0
    assert (
        "OAuth token refresh failed: Invalid Spotify authorization state" in caplog.text
    )
    assert "Run `mopidy spotify auth webapi` to replace it" in caplog.text


def test_get_fails_cleanly_when_auth_json_is_not_utf8(
    config: dict[str, Any],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
):
    refresh_token_path = tmp_path / "auth.json"
    refresh_token_path.write_bytes(b"\xff")
    client = _spotify_client(
        client_id=config["spotify"]["client_id"],
        client_secret=config["spotify"]["client_secret"],
        proxy_config=None,
        auth_state_path=refresh_token_path,
    )

    assert client.token() is None
    assert "Could not load Spotify authorization state" in caplog.text


def test_get_uses_stored_refresh_token_without_legacy_client_id(
    httpx_mock: HTTPXMock,
    web_track_mock: dict[str, Any],
    mock_time: mock.Mock,
    tmp_path: Path,
):
    refresh_token_path = tmp_path / "auth.json"
    refresh_token_path.write_text(
        json.dumps(
            {
                "version": 1,
                "mode": "pkce",
                "state": "authorized",
                "refresh_token": {
                    "storage": "inline",
                    "value": "refresh-token-1",
                },
            }
        ),
        encoding="utf-8",
    )
    oauth_client = _spotify_client(
        client_id=None,
        client_secret=None,
        proxy_config=None,
        auth_state_path=refresh_token_path,
    )
    httpx_mock.add_response(
        method="POST",
        url="https://accounts.spotify.com/api/token",
        json={
            "access_token": "access-token-2",
            "token_type": "Bearer",
            "expires_in": 3600,
        },
        match_content=urllib.parse.urlencode(
            {
                "client_id": pkce.CLIENT_ID,
                "grant_type": "refresh_token",
                "refresh_token": "refresh-token-1",
            }
        ).encode(),
    )
    httpx_mock.add_response(
        method="GET",
        url="https://api.spotify.com/v1/tracks/abc",
        json=web_track_mock,
    )
    mock_time.return_value = 1000

    result = oauth_client.get("tracks/abc")

    assert result["uri"] == "spotify:track:abc"


def test_bad_client_credentials(httpx_mock: HTTPXMock, oauth_client: web.OAuthClient):
    bad_response = {
        "error": "invalid_client",
        "error_description": "Client not known.",
    }
    httpx_mock.add_response(
        method="POST",
        url="https://auth.mopidy.com/spotify/token",
        json=bad_response,
        status_code=401,
    )

    result = oauth_client.get("tracks/abc")

    assert result == {}


def test_auth_returns_invalid_json(
    httpx_mock: HTTPXMock,
    oauth_client: web.OAuthClient,
    caplog: pytest.LogCaptureFixture,
):
    httpx_mock.add_response(
        method="POST", url="https://auth.mopidy.com/spotify/token", text="scope"
    )

    result = oauth_client.get("tracks/abc")

    assert result == {}
    assert "JSON decoding https://auth.mopidy.com/spotify/token failed" in caplog.text


def test_spotify_returns_invalid_json(
    httpx_mock: HTTPXMock,
    skip_refresh_token: mock.Mock,
    oauth_client: web.OAuthClient,
    caplog: pytest.LogCaptureFixture,
):
    httpx_mock.add_response(
        method="GET", url="https://api.spotify.com/v1/tracks/abc", text="abc"
    )

    result = oauth_client.get("tracks/abc")

    assert result == {}
    assert "JSON decoding https://api.spotify.com/v1/tracks/abc failed" in caplog.text


def test_auth_offline(
    httpx_mock: HTTPXMock,
    oauth_client: web.OAuthClient,
    caplog: pytest.LogCaptureFixture,
):
    httpx_mock.add_response(
        method="POST",
        url="https://auth.mopidy.com/spotify/token",
        json={"error": "not found"},
        status_code=404,
    )

    result = oauth_client.get("tracks/abc")

    assert result == {}
    assert "Fetching https://auth.mopidy.com/spotify/token failed" in caplog.text


def test_spotify_offline(
    httpx_mock: HTTPXMock,
    web_oauth_mock: dict[str, Any],
    oauth_client: web.OAuthClient,
    caplog: pytest.LogCaptureFixture,
):
    httpx_mock.add_response(
        method="POST",
        url="https://auth.mopidy.com/spotify/token",
        json=web_oauth_mock,
    )
    httpx_mock.add_response(
        method="GET",
        url="https://api.spotify.com/v1/tracks/abc",
        json={"error": "not found"},
        status_code=404,
    )

    result = oauth_client.get("tracks/abc")

    assert result == {}
    assert "Fetching https://api.spotify.com/v1/tracks/abc failed" in caplog.text


def test_auth_missing_access_token(
    httpx_mock: HTTPXMock,
    web_oauth_mock: dict[str, Any],
    oauth_client: web.OAuthClient,
    caplog: pytest.LogCaptureFixture,
):
    no_access_token = web_oauth_mock
    del no_access_token["access_token"]
    httpx_mock.add_response(
        method="POST",
        url="https://auth.mopidy.com/spotify/token",
        json=no_access_token,
    )

    oauth_client._headers["Authorization"] = "Bearer 01234...abcde"

    result = oauth_client.get("tracks/abc")

    assert len(httpx_mock.get_requests()) == 1
    assert oauth_client._headers["Authorization"] == "Bearer 01234...abcde"
    assert result == {}
    assert "OAuth token refresh failed: missing access_token" in caplog.text


def test_auth_wrong_token_type(
    httpx_mock: HTTPXMock,
    web_oauth_mock: dict[str, Any],
    oauth_client: web.OAuthClient,
    caplog: pytest.LogCaptureFixture,
):
    wrong_token_type = web_oauth_mock
    wrong_token_type["token_type"] = "something"  # noqa: S105
    httpx_mock.add_response(
        method="POST",
        url="https://auth.mopidy.com/spotify/token",
        json=wrong_token_type,
    )

    oauth_client._headers["Authorization"] = "Bearer 01234...abcde"

    result = oauth_client.get("tracks/abc")

    assert len(httpx_mock.get_requests()) == 1
    assert oauth_client._headers["Authorization"] == "Bearer 01234...abcde"
    assert result == {}
    assert "OAuth token refresh failed: wrong token_type" in caplog.text


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("no-store", 100),
        ("max-age=1", 101),
        ("max-age=2000", 2100),
        ("max-age=2000, foo", 2100),
        ("stuff, max-age=500", 600),
        ("max-age=junk", 100),
        ("", 100),
    ],
)
def test_parse_cache_control(mock_time: mock.Mock, header: str, expected: int):
    mock_time.return_value = 100
    mock_response = mock.Mock(headers={"Cache-Control": header})

    expires = web.WebResponse._parse_cache_control(mock_response)
    assert expires == expected


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("", None),
        ('" "', None),
        ("33a6ff", None),
        ('"33a6ff"', '"33a6ff"'),
        ('"33"a6ff"', None),
        ('"33\na6ff"', None),
        ('W/"33a6ff"', '"33a6ff"'),
        ('"#aa44-cc1-23==@!"', '"#aa44-cc1-23==@!"'),
    ],
)
def test_parse_etag(header: str, expected: str | None):
    mock_time.return_value = 100
    mock_response = mock.Mock(headers={"ETag": header})

    expires = web.WebResponse._parse_etag(mock_response)
    assert expires == expected


@pytest.mark.parametrize(
    ("status_code", "expected"), [(200, True), (301, True), (400, False)]
)
def test_web_response_status_ok(status_code: int, expected: bool):
    response = web.WebResponse("https://foo.com", {}, status_code=status_code)
    assert response.status_ok == expected


@pytest.mark.parametrize(
    ("status_code", "expected"),
    [(200, False), (301, False), (304, True), (400, False)],
)
def test_web_response_status_unchanged(status_code: int, expected: bool):
    response = web.WebResponse("https://foo.com", {}, status_code=status_code)
    assert not response._from_cache
    assert response.status_unchanged == expected


def test_web_response_status_unchanged_from_cache():
    response = web.WebResponse("https://foo.com", {})

    assert not response.status_unchanged

    response.still_valid(expiry_strategy=web.ExpiryStrategy.FORCE_FRESH)

    assert response.status_unchanged

    response.updated(response)

    assert not response.status_unchanged


@pytest.mark.parametrize(
    ("etag", "expected"),
    [
        ('"1234"', {"If-None-Match": '"1234"'}),
        ("fish", {"If-None-Match": "fish"}),
        (None, {}),
    ],
)
def test_web_response_etag_headers(etag: str | None, expected: dict[str, str]):
    response = web.WebResponse("https://foo.com", {}, etag=etag)
    assert response.etag_headers == expected


@pytest.mark.parametrize(
    ("etag", "status", "expected", "expected_etag", "expected_msg"),
    [
        ("abcd", 200, False, "abcd", "ETag mismatch"),
        ("abcd", 404, False, "abcd", "ETag mismatch"),
        ("abcd", 304, True, "efgh", "ETag match"),
        (None, 304, False, None, ""),
    ],
)
def test_web_response_etag_updated(
    caplog: pytest.LogCaptureFixture,
    *,
    etag: str | None,
    status: int,
    expected: bool,
    expected_etag: str | None,
    expected_msg: str,
):
    response = web.WebResponse("https://foo.com", {}, expires=1.0, etag=etag)
    new_response = web.WebResponse(
        "https://foo.com", {}, expires=2.0, etag="efgh", status_code=status
    )
    assert response.updated(new_response) == expected
    assert response._etag == expected_etag
    assert expected_msg in caplog.text


def test_web_response_etag_updated_different(
    web_response_mock_etag: web.WebResponse, caplog: pytest.LogCaptureFixture
):
    new_response = web.WebResponse("https://foo.com", {}, status_code=304)
    assert not web_response_mock_etag.updated(new_response)
    assert "ETag mismatch (different URI) for" in caplog.text


@pytest.mark.parametrize(
    ("ok", "expected"),
    [
        (False, False),
        (True, True),
    ],
)
def test_should_cache_response(oauth_client: web.OAuthClient, ok: bool, expected: bool):
    response_mock = mock.Mock(status_ok=ok)
    result = oauth_client._should_cache_response(response_mock)
    assert result == expected


@pytest.mark.parametrize(
    ("path", "params", "expected"),
    [
        ("tracks/abc?foo=bar&foo=5", None, "tracks/abc?foo=5"),
        ("tracks/abc?foo=bar&bar=9", None, "tracks/abc?bar=9&foo=bar"),
        ("tracks/abc", {"foo": "bar"}, "tracks/abc?foo=bar"),
        ("tracks/abc?foo=bar", {"bar": "foo"}, "tracks/abc?bar=foo&foo=bar"),
        ("tracks/abc?foo=bar", {"foo": "foo"}, "tracks/abc?foo=foo"),
    ],
)
def test_normalise_query_string(
    oauth_client: web.OAuthClient,
    path: str,
    params: dict[str, str] | None,
    expected: str,
):
    result = oauth_client._normalise_query_string(path, params)
    assert result == expected


def test_web_response(
    httpx_mock: HTTPXMock,
    web_track_mock: dict[str, Any],
    mock_time: mock.Mock,
    skip_refresh_token: mock.Mock,
    oauth_client: web.OAuthClient,
):
    httpx_mock.add_response(
        method="GET",
        url="https://api.spotify.com/v1/tracks/abc",
        json=web_track_mock,
        headers={"Cache-Control": "max-age=2001", "ETag": '"12345"'},
        status_code=301,
    )
    mock_time.return_value = 53

    result = oauth_client.get("https://api.spotify.com/v1/tracks/abc")

    assert isinstance(result, web.WebResponse)
    assert result.url == "https://api.spotify.com/v1/tracks/abc"
    assert result.status_code == 301
    assert result._expires == 2054
    assert result._etag == '"12345"'
    assert result.still_valid()
    assert result.status_ok
    assert result["uri"] == "spotify:track:abc"


def test_cache_miss(
    httpx_mock: HTTPXMock,
    web_track_mock: dict[str, Any],
    skip_refresh_token: mock.Mock,
    oauth_client: web.OAuthClient,
):
    cache = {}
    httpx_mock.add_response(
        method="GET",
        url="https://api.spotify.com/v1/tracks/abc",
        json=web_track_mock,
    )

    result = oauth_client.get("https://api.spotify.com/v1/tracks/abc", cache)
    assert len(httpx_mock.get_requests()) == 1
    assert result["uri"] == "spotify:track:abc"
    assert oauth_client._should_cache_response(result)
    assert cache["https://api.spotify.com/v1/tracks/abc"] == result


def test_cache_response_still_valid(
    httpx_mock: HTTPXMock,
    web_response_mock: web.WebResponse,
    mock_time: mock.Mock,
    skip_refresh_token: mock.Mock,
    oauth_client: web.OAuthClient,
    *,
    caplog: pytest.LogCaptureFixture,
):
    cache = {"https://api.spotify.com/v1/tracks/abc": web_response_mock}
    mock_time.return_value = 0

    assert web_response_mock.still_valid()
    assert "Cached data fresh for" in caplog.text

    result = oauth_client.get("https://api.spotify.com/v1/tracks/abc", cache)
    assert len(httpx_mock.get_requests()) == 0
    assert result["uri"] == "spotify:track:abc"


def test_cache_response_expired(
    httpx_mock: HTTPXMock,
    web_response_mock: web.WebResponse,
    skip_refresh_token: mock.Mock,
    oauth_client: web.OAuthClient,
    caplog: pytest.LogCaptureFixture,
):
    cache = {"https://api.spotify.com/v1/tracks/abc": web_response_mock}
    httpx_mock.add_response(
        method="GET",
        url="https://api.spotify.com/v1/tracks/abc",
        json={"uri": "new"},
    )

    assert not web_response_mock.still_valid()
    assert "Cached data expired for" in caplog.text

    result = oauth_client.get("https://api.spotify.com/v1/tracks/abc", cache)
    assert len(httpx_mock.get_requests()) == 1
    assert result["uri"] == "new"


def test_cache_response_still_valid_strategy(mock_time: mock.Mock):
    response = web.WebResponse("foo", {}, expires=9999 + 1)
    mock_time.return_value = 9999

    assert response.still_valid() is True
    assert response.still_valid(expiry_strategy=None) is True
    assert response.still_valid(expiry_strategy=web.ExpiryStrategy.FORCE_FRESH) is True
    assert (
        response.still_valid(expiry_strategy=web.ExpiryStrategy.FORCE_EXPIRED) is False
    )


def test_cache_response_force_fresh(
    httpx_mock: HTTPXMock,
    web_response_mock: web.WebResponse,
    skip_refresh_token: mock.Mock,
    oauth_client: web.OAuthClient,
    mock_time: mock.Mock,
    *,
    caplog: pytest.LogCaptureFixture,
):
    cache = {"https://api.spotify.com/v1/tracks/abc": web_response_mock}
    mock_time.return_value = 9999

    assert not web_response_mock.still_valid()
    assert "Cached data expired for" in caplog.text

    assert web_response_mock.still_valid(expiry_strategy=web.ExpiryStrategy.FORCE_FRESH)
    assert "Cached data force-fresh for" in caplog.text

    result = oauth_client.get(
        "https://api.spotify.com/v1/tracks/abc",
        cache,
        expiry_strategy=web.ExpiryStrategy.FORCE_FRESH,
    )
    assert len(httpx_mock.get_requests()) == 0
    assert result["uri"] == "spotify:track:abc"


def test_dont_cache_bad_status(
    httpx_mock: HTTPXMock,
    web_track_mock: dict[str, Any],
    skip_refresh_token: mock.Mock,
    oauth_client: web.OAuthClient,
):
    cache = {}
    httpx_mock.add_response(
        method="GET",
        url="https://api.spotify.com/v1/tracks/abc",
        json=web_track_mock,
        status_code=404,
    )

    result = oauth_client.get("https://api.spotify.com/v1/tracks/abc", cache)
    assert result.status_code == 404
    assert not oauth_client._should_cache_response(result)
    assert "https://api.spotify.com/v1/tracks/abc" not in cache


def test_cache_key_uses_path(
    httpx_mock: HTTPXMock,
    web_track_mock: dict[str, Any],
    skip_refresh_token: mock.Mock,
    oauth_client: web.OAuthClient,
):
    cache = {}
    httpx_mock.add_response(
        method="GET",
        url="https://api.spotify.com/v1/tracks/abc",
        json=web_track_mock,
    )

    result = oauth_client.get("tracks/abc", cache)
    assert len(httpx_mock.get_requests()) == 1
    assert cache["tracks/abc"] == result
    assert result.url == "https://api.spotify.com/v1/tracks/abc"


def test_cache_normalised_query_string(
    httpx_mock: HTTPXMock,
    mock_time: mock.Mock,
    skip_refresh_token: mock.Mock,
    oauth_client: web.OAuthClient,
):
    cache = {}
    url = "https://api.spotify.com/v1/tracks/abc"
    httpx_mock.add_response(
        method="GET",
        url=f"{url}?b=bar&f=foo",
        json={"uri": "foobar"},
    )
    httpx_mock.add_response(
        method="GET",
        url=f"{url}?b=bar&f=cat",
        json={"uri": "cat"},
    )
    mock_time.return_value = 0

    r1 = oauth_client.get("tracks/abc?f=foo&b=bar", cache)
    r2 = oauth_client.get("tracks/abc?b=bar&f=foo", cache)
    r3 = oauth_client.get("tracks/abc?b=bar&f=cat", cache)
    assert len(httpx_mock.get_requests()) == 2
    assert r1["uri"] == "foobar"
    assert r1 == r2
    assert r1 != r3
    assert "tracks/abc?b=bar&f=foo" in cache
    assert "tracks/abc?b=bar&f=cat" in cache


@pytest.mark.parametrize(("status", "unchanged"), [(304, True), (200, False)])
def test_cache_expired_with_etag(
    httpx_mock: HTTPXMock,
    web_response_mock_etag: web.WebResponse,
    mock_time: mock.Mock,
    skip_refresh_token: mock.Mock,
    oauth_client: web.OAuthClient,
    *,
    caplog: pytest.LogCaptureFixture,
    status: int,
    unchanged: bool,
):
    cache = {"tracks/abc": web_response_mock_etag}
    httpx_mock.add_response(
        method="GET",
        url="https://api.spotify.com/v1/tracks/abc",
        status_code=status,
    )
    mock_time.return_value = web_response_mock_etag._expires + 1
    assert not cache["tracks/abc"].still_valid()

    result = oauth_client.get("tracks/abc", cache)
    assert len(httpx_mock.get_requests()) == 1
    assert httpx_mock.get_requests()[0].headers["If-None-Match"] == '"1234"'
    assert cache["tracks/abc"] == result
    assert result.status_unchanged is unchanged
    assert (result.items() == web_response_mock_etag.items()) == unchanged


def test_cache_miss_no_etag(
    httpx_mock: HTTPXMock,
    web_response_mock_etag: web.WebResponse,
    skip_refresh_token: mock.Mock,
    oauth_client: web.OAuthClient,
):
    cache = {"tracks/abc": web_response_mock_etag}
    httpx_mock.add_response(
        method="GET",
        url="https://api.spotify.com/v1/tracks/xyz",
        json={"uri": "spotify:track:xyz"},
    )

    result = oauth_client.get("tracks/xyz", cache)
    assert len(httpx_mock.get_requests()) == 1
    assert "If-None-Match" not in httpx_mock.get_requests()[0].headers
    assert result["uri"] == "spotify:track:xyz"
    assert cache["tracks/xyz"] == result


def test_increase_expiry(web_response_mock: web.WebResponse):
    web_response_mock.increase_expiry(30)

    assert web_response_mock._expires == 1030


def test_increase_expiry_skipped_for_bad_status(web_response_mock: web.WebResponse):
    web_response_mock.status_code = 404

    web_response_mock.increase_expiry(30)

    assert web_response_mock._expires == 1000


def test_increase_expiry_skipped_for_cached_response(
    web_response_mock: web.WebResponse,
):
    web_response_mock._from_cache = True

    web_response_mock.increase_expiry(30)

    assert web_response_mock._expires == 1000


def test_fresh_response_changed(
    httpx_mock: HTTPXMock, skip_refresh_token: mock.Mock, oauth_client: web.OAuthClient
):
    cache = {}
    httpx_mock.add_response(method="GET", url="https://api.spotify.com/v1/foo", json={})

    result = oauth_client.get("foo", cache)

    assert len(httpx_mock.get_requests()) == 1
    assert not result.status_unchanged


def test_cached_response_unchanged(
    httpx_mock: HTTPXMock,
    web_response_mock: web.WebResponse,
    skip_refresh_token: mock.Mock,
    oauth_client: web.OAuthClient,
    mock_time: mock.Mock,
):
    cache = {"foo": web_response_mock}
    mock_time.return_value = 0

    result = oauth_client.get("foo", cache)

    assert len(httpx_mock.get_requests()) == 0
    assert result.status_unchanged


def test_updated_responses_changed(
    httpx_mock: HTTPXMock,
    web_response_mock: web.WebResponse,
    oauth_client: web.OAuthClient,
    mock_time: mock.Mock,
):
    cache = {"foo": web_response_mock}
    httpx_mock.add_response(method="GET", url="https://api.spotify.com/v1/foo", json={})
    oauth_client._expires = 2000
    mock_time.return_value = 1001

    result = oauth_client.get("foo", cache)

    assert len(httpx_mock.get_requests()) == 1
    assert not result.status_unchanged


@pytest.fixture
def spotify_client(config: dict[str, Any]) -> web.SpotifyOAuthClient:
    client = _spotify_client(
        client_id=config["spotify"]["client_id"],
        client_secret=config["spotify"]["client_secret"],
        proxy_config=None,
    )
    client.user_id = "alice"
    return client


def url(endpoint: str) -> str:
    return f"https://api.spotify.com/v1/{endpoint}"


@pytest.fixture(scope="module")
def playlist_parms() -> str:
    return urllib.parse.urlencode(
        {
            "fields": web.SpotifyOAuthClient.PLAYLIST_FIELDS,
            "market": "from_token",
        }
    )


@pytest.fixture(scope="module")
def playlist_tracks_parms() -> str:
    return urllib.parse.urlencode(
        {"fields": web.SpotifyOAuthClient.TRACK_FIELDS, "market": "from_token"}
    )


@pytest.fixture
def bar_playlist(playlist_parms: str) -> dict[str, Any]:
    return {
        "href": url(f"playlists/bar?{playlist_parms}"),
        "tracks": {"items": [0]},
    }


@pytest.fixture
def foo_playlist_tracks(playlist_tracks_parms: str) -> dict[str, Any]:
    return {
        "href": url(f"playlists/foo/tracks?{playlist_tracks_parms}"),
        "items": [3, 4, 5],
    }


@pytest.fixture
def foo_playlist(
    playlist_parms: str, foo_playlist_tracks: dict[str, Any]
) -> dict[str, Any]:
    return {
        "href": url(f"playlists/foo?{playlist_parms}"),
        "tracks": {"items": [1, 2], "next": foo_playlist_tracks["href"]},
    }


@pytest.fixture
def foo_album_next_tracks() -> dict[str, Any]:
    params = urllib.parse.urlencode({"market": "from_token", "offset": 3})
    return {
        "href": url(f"albums/foo/tracks?{params}"),
        "items": [6, 7, 8],
        "next": None,
    }


@pytest.fixture
def foo_album(foo_album_next_tracks: dict[str, Any]) -> dict[str, Any]:
    params = urllib.parse.urlencode({"market": "from_token"})
    return {
        "href": url(f"albums/foo?{params}"),
        "id": "foo",
        "tracks": {
            "href": url(f"albums/foo/tracks?{params}"),
            "items": [3, 4, 5],
            "next": foo_album_next_tracks["href"],
        },
    }


@pytest.fixture
def foo_album_response(foo_album: dict[str, Any]) -> web.WebResponse:
    return web.WebResponse(foo_album["href"], foo_album)


@pytest.fixture
def artist_albums_mock(
    web_album_mock_base: dict[str, Any], web_album_mock_base2: dict[str, Any]
) -> dict[str, Any]:
    params = urllib.parse.urlencode(
        {"market": "from_token", "include_groups": "single,album"}
    )
    return {
        "href": url(f"artists/abba/albums?{params}"),
        "items": [web_album_mock_base, web_album_mock_base2],
        "next": None,
    }


@pytest.mark.usefixtures("skip_refresh_token")
class TestSpotifyOAuthClient:
    @pytest.mark.parametrize(
        "field",
        [
            ("next"),
            ("items(track"),
            ("type"),
            ("uri"),
            ("name"),
            ("is_playable"),
            ("linked_from"),
        ],
    )
    def test_track_required_fields(self, field: str):
        assert field in web.SpotifyOAuthClient.TRACK_FIELDS

    @pytest.mark.parametrize(
        "field",
        [("name"), ("type"), ("uri"), ("snapshot_id"), ("tracks")],
    )
    def test_playlist_required_fields(self, field: str):
        assert field in web.SpotifyOAuthClient.PLAYLIST_FIELDS

    def test_configures_proxy(self, httpx_mock: HTTPXMock):
        proxy_config = {
            "scheme": "https",
            "hostname": "my-proxy.example.com",
            "port": 8080,
            "username": "alice",
            "password": "s3cret",
        }
        client = _spotify_client(
            client_id=None, client_secret=None, proxy_config=proxy_config
        )

        httpx_mock.add_response(
            url=url("me"),
            proxy_url="https://alice:s3cret@my-proxy.example.com:8080/",
        )

        assert client._client.get(url("me")).is_success

    def test_configures_web_api_url(self, spotify_client: web.SpotifyOAuthClient):
        assert spotify_client._base_url == "https://api.spotify.com/v1"

    def test_login_alice(
        self,
        httpx_mock: HTTPXMock,
        spotify_client: web.SpotifyOAuthClient,
        caplog: pytest.LogCaptureFixture,
    ):
        spotify_client.user_id = None
        httpx_mock.add_response(method="GET", url=url("me"), json={"id": "alice"})

        assert spotify_client.login()
        assert spotify_client.user_id == "alice"
        assert "Logged into Spotify Web API as alice" in caplog.text

    def test_login_fails(
        self,
        httpx_mock: HTTPXMock,
        spotify_client: web.SpotifyOAuthClient,
        caplog: pytest.LogCaptureFixture,
    ):
        spotify_client.user_id = None
        httpx_mock.add_response(method="GET", url=url("me"), json={})

        assert not spotify_client.login()
        assert spotify_client.user_id is None
        assert "Failed to load Spotify user profile" in caplog.text

    def test_get_one_unauthorized_tells_how_to_authorize(
        self,
        httpx_mock: HTTPXMock,
        spotify_client: web.SpotifyOAuthClient,
        caplog: pytest.LogCaptureFixture,
    ):
        httpx_mock.add_response(
            method="GET",
            url=url("foo"),
            status_code=401,
            json={"error": {"status": 401, "message": "Invalid access token"}},
        )

        result = spotify_client.get_one("foo")

        assert result == {}
        assert (
            "Run `mopidy spotify auth webapi`, and then restart Mopidy" in caplog.text
        )

    def test_get_one_error(
        self,
        httpx_mock: HTTPXMock,
        spotify_client: web.SpotifyOAuthClient,
        caplog: pytest.LogCaptureFixture,
    ):
        httpx_mock.add_response(
            method="GET",
            url=url("foo"),
            json={"error": "bar"},
        )

        result = spotify_client.get_one("foo", json={})

        assert result == {}
        assert "Spotify Web API request failed: bar" in caplog.text

    def test_get_one_cached(
        self, httpx_mock: HTTPXMock, spotify_client: web.SpotifyOAuthClient
    ):
        httpx_mock.add_response(method="GET", url=url("foo"))

        spotify_client.get_one("foo")
        spotify_client.get_one("foo")

        assert len(httpx_mock.get_requests()) == 1
        assert "foo" in spotify_client._cache

    def test_get_one_increased_expiry(
        self,
        httpx_mock: HTTPXMock,
        mock_time: mock.Mock,
        spotify_client: web.SpotifyOAuthClient,
    ):
        httpx_mock.add_response(method="GET", url=url("foo"))
        mock_time.return_value = 1000

        result = spotify_client.get_one("foo")

        assert result._expires == 1000 + spotify_client.DEFAULT_EXTRA_EXPIRY

    def test_get_one_retry_header(
        self,
        httpx_mock: HTTPXMock,
        spotify_client: web.SpotifyOAuthClient,
        caplog: pytest.LogCaptureFixture,
    ):
        spotify_client._timeout = 0
        httpx_mock.add_response(
            method="GET",
            url=url("foo"),
            status_code=429,
            headers={"Retry-After": "66"},
        )

        result = spotify_client.get_one("foo")

        assert result == {}
        assert (
            "Retrying https://api.spotify.com/v1/foo in 66.000 seconds." in caplog.text
        )

    def test_get_all(
        self, httpx_mock: HTTPXMock, spotify_client: web.SpotifyOAuthClient
    ):
        httpx_mock.add_response(
            method="GET", url=url("page1"), json={"n": 1, "next": "page2"}
        )
        httpx_mock.add_response(method="GET", url=url("page2"), json={"n": 2})

        results = list(spotify_client.get_all("page1"))

        assert len(results) == 2
        assert results[0].get("n") == 1
        assert results[1].get("n") == 2

    def test_get_all_none(
        self, httpx_mock: HTTPXMock, spotify_client: web.SpotifyOAuthClient
    ):
        results = list(spotify_client.get_all(None))

        assert len(httpx_mock.get_requests()) == 0
        assert len(results) == 0

    def test_get_user_playlists_empty(
        self, httpx_mock: HTTPXMock, spotify_client: web.SpotifyOAuthClient
    ):
        httpx_mock.add_response(
            method="GET", url=url("users/alice/playlists?limit=50"), json={}
        )

        result = list(spotify_client.get_user_playlists())

        assert len(httpx_mock.get_requests()) == 1
        assert len(result) == 0

    @pytest.mark.parametrize(
        ("refresh", "strategy"),
        [
            (True, web.ExpiryStrategy.FORCE_EXPIRED),
            (False, None),
        ],
    )
    def test_get_user_playlists_get_all(
        self,
        spotify_client: web.SpotifyOAuthClient,
        refresh: bool,
        strategy: web.ExpiryStrategy | None,
    ):
        spotify_client.get_all = mock.Mock(return_value=[])

        result = list(spotify_client.get_user_playlists(refresh=refresh))

        spotify_client.get_all.assert_called_once_with(
            "users/alice/playlists",
            params={"limit": 50},
            expiry_strategy=strategy,
        )
        assert len(result) == 0

    def test_get_user_playlists_sets_params(
        self, httpx_mock: HTTPXMock, spotify_client: web.SpotifyOAuthClient
    ):
        httpx_mock.add_response(
            method="GET", url=url("users/alice/playlists?limit=50"), json={}
        )

        list(spotify_client.get_user_playlists())

        assert len(httpx_mock.get_requests()) == 1
        encoded_params = urllib.parse.urlencode({"limit": 50})
        assert httpx_mock.get_requests()[0].url == url(
            f"users/alice/playlists?{encoded_params}"
        )

    def test_get_user_playlists(
        self, httpx_mock: HTTPXMock, spotify_client: web.SpotifyOAuthClient
    ):
        httpx_mock.add_response(
            method="GET",
            url=url("users/alice/playlists?limit=50"),
            json={
                "next": url("users/alice/playlists?offset=50"),
                "items": ["playlist0", "playlist1", "playlist2"],
            },
        )
        httpx_mock.add_response(
            method="GET",
            url=url("users/alice/playlists?limit=50&offset=50"),
            json={
                "next": None,
                "items": ["playlist3", "playlist4", "playlist5"],
            },
        )

        results = list(spotify_client.get_user_playlists())

        assert len(httpx_mock.get_requests()) == 2
        assert len(results) == 6
        assert [f"playlist{i}" for i in range(6)] == results

    def test_with_all_tracks_error(
        self,
        httpx_mock: HTTPXMock,
        spotify_client: web.SpotifyOAuthClient,
        foo_album_response: web.WebResponse,
        caplog: pytest.LogCaptureFixture,
    ):
        httpx_mock.add_response(
            method="GET",
            url=foo_album_response["tracks"]["next"],
            json={"error": "baz"},
        )

        result = spotify_client._with_all_tracks(foo_album_response)

        assert result == {}
        assert "Spotify Web API request failed: baz" in caplog.text

    def test_with_all_tracks(
        self,
        httpx_mock: HTTPXMock,
        spotify_client: web.SpotifyOAuthClient,
        foo_album_response: web.WebResponse,
        foo_album_next_tracks: dict[str, Any],
    ):
        httpx_mock.add_response(
            method="GET",
            url=foo_album_next_tracks["href"],
            json=foo_album_next_tracks,
        )

        result = spotify_client._with_all_tracks(foo_album_response)

        assert len(httpx_mock.get_requests()) == 1
        assert result["tracks"]["items"] == [3, 4, 5, 6, 7, 8]

    def test_with_all_tracks_uses_cached_tracks_when_unchanged(
        self,
        httpx_mock: HTTPXMock,
        mock_time: mock.Mock,
        foo_album_response: web.WebResponse,
        foo_album_next_tracks: dict[str, Any],
        spotify_client: web.SpotifyOAuthClient,
    ):
        httpx_mock.add_response(
            method="GET",
            url=foo_album_next_tracks["href"],
            json=foo_album_next_tracks,
        )
        mock_time.return_value = -1000

        result1 = spotify_client._with_all_tracks(foo_album_response)

        assert len(httpx_mock.get_requests()) == 1
        cache_keys = list(spotify_client._cache.keys())
        assert len(cache_keys) == 1

        mock_time.return_value = 1000

        foo_album_response.status_code = 304
        result2 = spotify_client._with_all_tracks(foo_album_response)

        assert len(httpx_mock.get_requests()) == 1
        assert result1 == result2

    @pytest.mark.parametrize(
        ("uri", "success"),
        [
            ("spotify:user:alice:playlist:bar", True),
            ("spotify:user:alice:playlist:fake", False),
            ("spotify:playlist:bar", True),
            ("spotify:track:foo", False),
            ("https://play.spotify.com/foo", False),
            ("total/junk", False),
        ],
    )
    def test_get_playlist(
        self,
        httpx_mock: HTTPXMock,
        spotify_client: web.SpotifyOAuthClient,
        bar_playlist: dict[str, Any],
        playlist_parms: str,
        *,
        uri: Uri,
        success: bool,
    ):
        httpx_mock.add_response(
            method="GET", url=bar_playlist["href"], json=bar_playlist, is_optional=True
        )
        httpx_mock.add_response(
            method="GET",
            url=url(f"playlists/fake?{playlist_parms}"),
            json=None,
            is_optional=True,
        )

        result = spotify_client.get_playlist(uri)

        if success:
            assert len(httpx_mock.get_requests()) == 1
            assert result == bar_playlist
        else:
            assert result == {}

    def test_get_playlist_sets_params_for_playlist(
        self,
        httpx_mock: HTTPXMock,
        spotify_client: web.SpotifyOAuthClient,
        playlist_parms: str,
    ):
        httpx_mock.add_response(
            method="GET", url=url(f"playlists/bar?{playlist_parms}"), json={}
        )

        spotify_client.get_playlist(Uri("spotify:playlist:bar"))

        assert len(httpx_mock.get_requests()) == 1
        assert str(httpx_mock.get_requests()[0].url).endswith(playlist_parms)

    def test_get_playlist_error(
        self,
        httpx_mock: HTTPXMock,
        foo_playlist: dict[str, Any],
        spotify_client: web.SpotifyOAuthClient,
        caplog: pytest.LogCaptureFixture,
    ):
        httpx_mock.add_response(
            method="GET",
            url=foo_playlist["href"],
            json={"error": "bar"},
        )

        result = spotify_client.get_playlist(Uri("spotify:playlist:foo"))

        assert result == {}
        assert "Spotify Web API request failed: bar" in caplog.text

    def test_get_playlist_sets_params_for_tracks(
        self,
        httpx_mock: HTTPXMock,
        foo_playlist: dict[str, Any],
        foo_playlist_tracks: dict[str, Any],
        spotify_client: web.SpotifyOAuthClient,
        playlist_tracks_parms: str,
    ):
        foo_playlist_tracks["next"] = f"{foo_playlist_tracks['href']}&offset=10"
        httpx_mock.add_response(
            method="GET",
            url=foo_playlist["href"],
            json=foo_playlist,
        )
        httpx_mock.add_response(
            method="GET",
            url=foo_playlist_tracks["href"],
            json=foo_playlist_tracks,
        )
        httpx_mock.add_response(method="GET", url=foo_playlist_tracks["next"], json={})

        spotify_client.get_playlist(Uri("spotify:playlist:foo"))

        assert len(httpx_mock.get_requests()) == 3
        assert str(httpx_mock.get_requests()[1].url).endswith(playlist_tracks_parms)
        assert str(httpx_mock.get_requests()[2].url).endswith(
            f"{playlist_tracks_parms}&offset=10"
        )

    def test_get_playlist_collates_tracks(
        self,
        httpx_mock: HTTPXMock,
        foo_playlist: dict[str, Any],
        foo_playlist_tracks: dict[str, Any],
        spotify_client: web.SpotifyOAuthClient,
    ):
        httpx_mock.add_response(
            method="GET",
            url=foo_playlist["href"],
            json=foo_playlist,
        )
        httpx_mock.add_response(
            method="GET",
            url=foo_playlist_tracks["href"],
            json=foo_playlist_tracks,
        )

        result = spotify_client.get_playlist(Uri("spotify:playlist:foo"))

        assert len(httpx_mock.get_requests()) == 2
        assert result["tracks"]["items"] == [1, 2, 3, 4, 5]

    @pytest.mark.parametrize(
        ("uri", "msg"),
        [
            ("spotify:artist:foo", "Spotify playlist"),
            ("my-bad-uri", "Spotify"),
        ],
    )
    def test_get_playlist_error_msg(
        self,
        spotify_client: web.SpotifyOAuthClient,
        caplog: pytest.LogCaptureFixture,
        uri: Uri,
        msg: str,
    ):
        assert spotify_client.get_playlist(uri) == {}
        assert f"Could not parse {uri!r} as a {msg} URI" in caplog.text

    @pytest.mark.parametrize(("user_id", "expected"), [("alice", True), (None, False)])
    def test_logged_in(
        self,
        spotify_client: web.SpotifyOAuthClient,
        user_id: str | None,
        expected: bool,
    ):
        spotify_client.user_id = user_id

        assert spotify_client.logged_in is expected

    def test_get_albums(
        self,
        httpx_mock: HTTPXMock,
        foo_album: dict[str, Any],
        foo_album_next_tracks: dict[str, Any],
        spotify_client: web.SpotifyOAuthClient,
    ):
        httpx_mock.add_response(
            method="GET",
            url=url("albums?ids=foo&market=from_token"),
            json={"albums": [foo_album]},
        )
        httpx_mock.add_response(
            method="GET",
            url=foo_album_next_tracks["href"],
            json=foo_album_next_tracks,
        )

        link = web.WebLink.from_uri(Uri("spotify:album:foo"))
        results = list(spotify_client.get_albums([link]))

        assert len(httpx_mock.get_requests()) == 2
        assert len(results) == 1
        assert results[0]["tracks"]["items"] == [3, 4, 5, 6, 7, 8]

    def test_get_album_wrong_linktype(
        self,
        httpx_mock: HTTPXMock,
        spotify_client: web.SpotifyOAuthClient,
        caplog: pytest.LogCaptureFixture,
    ):
        link = web.WebLink.from_uri(Uri("spotify:album:abba"))
        link.type = "your"
        results = list(spotify_client.get_albums([link]))

        assert len(httpx_mock.get_requests()) == 0
        assert len(results) == 0
        assert "Expecting Spotify album URI" in caplog.text

    @pytest.mark.parametrize("all_tracks", [True, False])
    def test_get_artist_albums(
        self,
        httpx_mock: HTTPXMock,
        artist_albums_mock: dict[str, Any],
        web_album_mock: dict[str, Any],
        web_album_mock2: dict[str, Any],
        spotify_client: web.SpotifyOAuthClient,
        *,
        all_tracks: bool,
    ):
        httpx_mock.add_response(
            method="GET",
            url=url(
                "artists/abba/albums?market=from_token&include_groups=single%2Calbum"
            ),
            json=artist_albums_mock,
        )
        spotify_client.get_albums = mock.Mock(
            return_value=[web_album_mock, web_album_mock2]
        )

        link = web.WebLink.from_uri(Uri("spotify:artist:abba"))
        results = list(spotify_client.get_artist_albums(link, all_tracks=all_tracks))

        assert len(httpx_mock.get_requests()) == 1
        assert spotify_client.get_albums.call_count == (1 if all_tracks else 0)
        assert len(results) == 2
        assert results[0]["name"] == "DEF 456"
        assert results[1]["name"] == "XYZ 789"

        if all_tracks:
            assert results[0]["tracks"]
            assert results[1]["tracks"]
        else:
            assert "tracks" not in results[0]
            assert "tracks" not in results[1]

    def test_get_artist_albums_error(
        self,
        httpx_mock: HTTPXMock,
        spotify_client: web.SpotifyOAuthClient,
        caplog: pytest.LogCaptureFixture,
    ):
        httpx_mock.add_response(
            method="GET",
            url=url(
                "artists/abba/albums?market=from_token&include_groups=single%2Calbum"
            ),
            json={"error": "bar"},
        )

        link = web.WebLink.from_uri(Uri("spotify:artist:abba"))
        results = list(spotify_client.get_artist_albums(link))

        assert len(httpx_mock.get_requests()) == 1
        assert len(results) == 0
        assert "Spotify Web API request failed" in caplog.text

    def test_get_artist_albums_wrong_linktype(
        self,
        httpx_mock: HTTPXMock,
        spotify_client: web.SpotifyOAuthClient,
        caplog: pytest.LogCaptureFixture,
    ):
        link = web.WebLink.from_uri(Uri("spotify:artist:abba"))
        link.type = "your"
        results = list(spotify_client.get_artist_albums(link))

        assert len(httpx_mock.get_requests()) == 0
        assert len(results) == 0
        assert "Expecting Spotify artist URI" in caplog.text

    def test_get_artist_albums_value_error(
        self,
        httpx_mock: HTTPXMock,
        web_album_mock: dict[str, Any],
        spotify_client: web.SpotifyOAuthClient,
        caplog: pytest.LogCaptureFixture,
    ):
        httpx_mock.add_response(
            method="GET",
            url=url(
                "artists/abba/albums?market=from_token&include_groups=single%2Calbum"
            ),
            json={
                "href": url("artists/abba/albums"),
                "items": [{"uri": "BLOPP"}, web_album_mock],
                "next": None,
            },
        )
        spotify_client.get_albums = mock.Mock(return_value=[web_album_mock])

        link = web.WebLink.from_uri(Uri("spotify:artist:abba"))
        results = list(spotify_client.get_artist_albums(link))

        album_link = web.WebLink.from_uri(Uri(web_album_mock["uri"]))
        assert len(httpx_mock.get_requests()) == 1
        assert spotify_client.get_albums.call_args == mock.call(
            [album_link],
        )
        assert len(results) == 1
        assert results[0]["name"] == "DEF 456"
        assert "Could not parse 'BLOPP' as a Spotify URI" in caplog.text

    @pytest.mark.parametrize(
        ("uri", "success"),
        [
            ("spotify:track:abc", True),
            ("spotify:track:xyz", False),
            ("spotify:user:alice:playlist:bar", False),
            ("spotify:playlist:bar", False),
            ("spotify:artist:baz", False),
            ("spotify:album:foo", False),
        ],
    )
    def test_get_track(
        self,
        httpx_mock: HTTPXMock,
        web_track_mock: dict[str, Any],
        spotify_client: web.SpotifyOAuthClient,
        uri: Uri,
        success: bool,
    ):
        httpx_mock.add_response(
            method="GET",
            url=url("tracks/abc?market=from_token"),
            json=web_track_mock,
            is_optional=True,
        )
        httpx_mock.add_response(
            method="GET",
            url=url("tracks/xyz?market=from_token"),
            json={},
            is_optional=True,
        )

        link = web.WebLink.from_uri(uri)
        result = spotify_client.get_track(link)

        if success:
            assert len(httpx_mock.get_requests()) == 1
            assert result == web_track_mock
        else:
            assert result == {}

    def test_get_artist_top_tracks(
        self,
        httpx_mock: HTTPXMock,
        web_track_mock: dict[str, Any],
        spotify_client: web.SpotifyOAuthClient,
    ):
        httpx_mock.add_response(
            method="GET",
            url=url("artists/baz/top-tracks?market=from_token"),
            json={"tracks": [web_track_mock, web_track_mock]},
        )
        link = web.WebLink.from_uri(Uri("spotify:artist:baz"))
        results = spotify_client.get_artist_top_tracks(link)

        assert len(httpx_mock.get_requests()) == 1
        assert len(results) == 2
        assert results[0]["name"] == "ABC 123"

    def test_get_artist_top_tracks_invalid_uri(
        self,
        httpx_mock: HTTPXMock,
        spotify_client: web.SpotifyOAuthClient,
        caplog: pytest.LogCaptureFixture,
    ):
        link = web.WebLink.from_uri(Uri("spotify:artist:baz"))
        link.type = "your"
        results = spotify_client.get_artist_top_tracks(link)

        assert len(httpx_mock.get_requests()) == 0
        assert len(results) == 0
        assert "Expecting Spotify artist URI" in caplog.text

    @pytest.mark.parametrize(
        ("link_type", "max_links"),
        [
            ("track", 50),
            ("artist", 50),
            ("album", 20),
        ],
    )
    def test_get_batch_max_ids_per_request(
        self,
        spotify_client: web.SpotifyOAuthClient,
        link_type: str,
        max_links: int,
    ):
        spotify_client.get_one = mock.Mock(return_value={})
        links = [
            web.WebLink.from_uri(Uri(f"spotify:{link_type}:{i}"))
            for i in range(max_links + 1)
        ]

        dict(spotify_client.get_batch(web.LinkType(link_type), links))

        assert spotify_client.get_one.call_count == 2

        request_ids_1 = spotify_client.get_one.call_args_list[0][1]["params"]["ids"]
        assert len(request_ids_1.split(",")) == max_links

        request_ids_2 = spotify_client.get_one.call_args_list[1][1]["params"]["ids"]
        assert len(request_ids_2.split(",")) == 1
        assert set(request_ids_2.split(",")) == (
            {link.id for link in links} - set(request_ids_1.split(","))
        )

    def test_get_batch_removes_duplicates(self, spotify_client: web.SpotifyOAuthClient):
        spotify_client.get_one = mock.Mock(return_value={})
        links = [web.WebLink.from_uri(Uri(f"spotify:track:{0}")) for i in range(100)]

        dict(spotify_client.get_batch(web.LinkType("track"), links))

        assert spotify_client.get_one.call_count == 1
        request_ids_1 = spotify_client.get_one.call_args_list[0][1]["params"]["ids"]
        assert request_ids_1 == links[0].id

    def test_get_batch_playlist(
        self,
        spotify_client: web.SpotifyOAuthClient,
        caplog: pytest.LogCaptureFixture,
    ):
        links = [web.WebLink.from_uri(Uri("spotify:playlist:foo"))]

        results = dict(spotify_client.get_batch(web.LinkType.PLAYLIST, links))

        assert results == {}
        assert "Cannot handle batched playlists" in caplog.text

    def test_get_batch_empty_results(self, spotify_client: web.SpotifyOAuthClient):
        spotify_client.get_one = mock.Mock(return_value={"tracks": [None]})
        links = [
            web.WebLink.from_uri(Uri("spotify:track:foo")),
            web.WebLink.from_uri(Uri("spotify:track:bar")),
        ]

        results = dict(spotify_client.get_batch(web.LinkType("track"), links))
        assert results == {}

    @pytest.mark.parametrize(
        ("res_types"),
        [
            ("tracks"),
            ("albums"),
        ],
    )
    def test_get_batch_web_response(
        self,
        httpx_mock: HTTPXMock,
        spotify_client: web.SpotifyOAuthClient,
        web_track_mock: dict[str, Any],
        web_album_mock: dict[str, Any],
        res_types: str,
    ):
        mock_res = web_track_mock if res_types == "tracks" else web_album_mock
        mock_id = mock_res["id"]
        mock_type = mock_res["type"]
        httpx_mock.add_response(
            method="GET",
            url=url(f"{res_types}?ids={mock_id}%2Cbar&market=from_token"),
            json={res_types: [mock_res]},
        )
        links = [
            web.WebLink.from_uri(Uri(f"spotify:{mock_type}:{mock_id}")),
            # Won't return result:
            web.WebLink.from_uri(Uri(f"spotify:{mock_type}:bar")),
        ]

        results = dict(spotify_client.get_batch(links[0].type, links))

        assert len(results) == 1
        result = results[links[0]]
        assert type(result) is web.WebResponse
        assert result.copy() == mock_res

    def test_get_batch_error(
        self,
        httpx_mock: HTTPXMock,
        spotify_client: web.SpotifyOAuthClient,
        web_album_mock: dict[str, Any],
        caplog: pytest.LogCaptureFixture,
    ):
        httpx_mock.add_response(
            method="GET",
            url=url("albums?ids=def&market=from_token"),
            json={"albums": [web_album_mock, {"error": "bar"}, None]},
        )

        link = web.WebLink.from_uri(Uri(web_album_mock["uri"]))
        results = dict(spotify_client.get_batch(link.type, [link]))

        assert len(httpx_mock.get_requests()) == 1
        assert len(results) == 1
        assert results[link]["name"] == "DEF 456"
        assert "Invalid batch item" in caplog.text


@pytest.mark.parametrize(
    ("uri", "type_", "id_"),
    [
        ("spotify:playlist:foo", web.LinkType.PLAYLIST, "foo"),
        ("spotify:track:bar", web.LinkType.TRACK, "bar"),
        ("spotify:artist:blah", web.LinkType.ARTIST, "blah"),
        ("spotify:album:stuff", web.LinkType.ALBUM, "stuff"),
        ("spotify:your:albums", web.LinkType.YOUR, None),
    ],
)
def test_weblink_from_uri_spotify_uri(uri: Uri, type_: web.LinkType, id_: str | None):
    result = web.WebLink.from_uri(uri)

    assert result.uri == uri
    assert result.type == type_
    assert result.id == id_
    assert result.owner is None


@pytest.mark.parametrize(
    ("uri", "id_", "owner"),
    [
        ("spotify:user:alice:playlist:foo", "foo", "alice"),
        ("spotify:user:alice:starred", None, "alice"),
        ("spotify:playlist:foo", "foo", None),
        ("http://open.spotify.com/playlist/foo", "foo", None),
        ("https://open.spotify.com/playlist/foo", "foo", None),
        ("https://play.spotify.com/playlist/foo", "foo", None),
    ],
)
def test_weblink_from_uri_playlist(uri: Uri, id_: str | None, owner: str | None):
    result = web.WebLink.from_uri(uri)

    assert result.uri == uri
    assert result.type == web.LinkType.PLAYLIST
    assert result.id == id_
    assert result.owner == owner


@pytest.mark.parametrize(
    "uri",
    [
        ("spotify:user:alice:track:foo"),
        ("local:user:alice:playlist:foo"),
        ("spotify:track:foo:bar"),
        ("https://yahoo.com/playlist/foo"),
        ("https://play.spotify.com/foo"),
        ("total/junk"),
        ("foo:bar"),
        ("spotify:baz"),
        ("spotify:artist"),
        ("spotify:album"),
        ("spotify:user"),
        ("spotify:playlist"),
        ("spotify:playlist:"),
    ],
)
def test_weblink_from_uri_raises(uri: Uri):
    with pytest.raises(ValueError, match=r"^Could not parse.*") as excinfo:
        web.WebLink.from_uri(uri)

    assert f"Could not parse {uri!r} as a Spotify URI" in str(excinfo.value)


def test_get_persists_proxy_bridge_ready_state(
    httpx_mock: HTTPXMock,
    config: dict[str, Any],
    tmp_path: Path,
    mock_time: mock.Mock,
    web_track_mock: dict[str, Any],
):
    refresh_token_path = tmp_path / "auth.json"
    client = _spotify_client(
        client_id=config["spotify"]["client_id"],
        client_secret=config["spotify"]["client_secret"],
        auth_state_path=refresh_token_path,
        proxy_config=None,
    )
    httpx_mock.add_response(
        method="POST",
        url="https://auth.mopidy.com/spotify/token",
        json={
            "access_token": "access-token-2",
            "token_type": "Bearer",
            "expires_in": 3600,
        },
        match_content=urllib.parse.urlencode(
            {"grant_type": "client_credentials"}
        ).encode(),
    )
    httpx_mock.add_response(
        method="GET",
        url="https://api.spotify.com/v1/tracks/abc",
        json=web_track_mock,
    )
    mock_time.return_value = 1000

    result = client.get("tracks/abc")

    assert result["uri"] == "spotify:track:abc"
    assert json.loads(refresh_token_path.read_text(encoding="utf-8")) == {
        "version": 1,
        "mode": "bridge",
        "state": "configured",
    }


def test_get_recovers_from_bridge_error_with_corrected_credentials(
    httpx_mock: HTTPXMock,
    config: dict[str, Any],
    tmp_path: Path,
    mock_time: mock.Mock,
):
    refresh_token_path = tmp_path / "auth.json"
    client = _spotify_client(
        client_id=config["spotify"]["client_id"],
        client_secret=config["spotify"]["client_secret"],
        auth_state_path=refresh_token_path,
        proxy_config=None,
    )
    httpx_mock.add_response(
        method="POST",
        url="https://auth.mopidy.com/spotify/token",
        json={
            "error": "invalid_grant",
            "error_description": "Bridge token expired",
        },
        status_code=400,
    )
    mock_time.return_value = 1000

    first_result = client.token()

    assert first_result is None
    rejection = json.loads(refresh_token_path.read_text(encoding="utf-8"))
    assert rejection.pop("credential_fingerprint")
    assert rejection == {
        "version": 1,
        "mode": "bridge",
        "state": "permanent_error",
        "error_code": "invalid_grant",
        "error_description": "Bridge token expired",
    }

    corrected_client = _spotify_client(
        client_id="corrected-client-id",
        client_secret="corrected-client-secret",  # noqa: S106
        auth_state_path=refresh_token_path,
        proxy_config=None,
    )
    httpx_mock.add_response(
        method="POST",
        url="https://auth.mopidy.com/spotify/token",
        json={
            "access_token": "access-token-2",
            "token_type": "Bearer",
            "expires_in": 3600,
        },
    )

    assert corrected_client.token() == "access-token-2"
    assert len(httpx_mock.get_requests()) == 2
    assert httpx_mock.get_requests()[1].headers["Authorization"] == (
        "Basic Y29ycmVjdGVkLWNsaWVudC1pZDpjb3JyZWN0ZWQtY2xpZW50LXNlY3JldA=="
    )
    assert json.loads(refresh_token_path.read_text(encoding="utf-8")) == {
        "version": 1,
        "mode": "bridge",
        "state": "configured",
    }
