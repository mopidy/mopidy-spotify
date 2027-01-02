import json
from pathlib import Path

import pytest
from pytest_httpx import HTTPXMock

from mopidy_spotify import web
from mopidy_spotify.oauth import providers, state, store
from mopidy_spotify.oauth.source import SpotifyAccessTokenSource


def client(
    path: Path, client_id: str | None, client_secret: str | None
) -> web.OAuthClient:
    return web.OAuthClient(
        base_url="https://api.spotify.com/v1",
        token_source=SpotifyAccessTokenSource(
            pkce=providers.PkceProvider(),
            bridge=providers.BridgeProvider(client_id, client_secret),
            auth_store=store.Store(path),
        ),
    )


@pytest.mark.parametrize(
    ("client_id", "client_secret"),
    [(None, None), ("bridge-id", None), (None, "bridge-secret")],
)
def test_configured_bridge_intent_survives_missing_credentials_until_supplied(
    httpx_mock: HTTPXMock,
    tmp_path: Path,
    client_id: str | None,
    client_secret: str | None,
    caplog: pytest.LogCaptureFixture,
):
    path = tmp_path / "auth.json"
    auth_store = store.Store(path)
    auth_store.configure_bridge()
    selected = auth_store.load()

    assert client(path, client_id, client_secret).token() is None

    assert len(httpx_mock.get_requests()) == 0
    assert auth_store.load() == selected
    assert "Configure both spotify/client_id and spotify/client_secret" in caplog.text

    httpx_mock.add_response(
        method="POST",
        url=web.BRIDGE_REFRESH_URL,
        json={"access_token": "bridge-token", "token_type": "Bearer"},
    )
    assert client(path, "bridge-id", "bridge-secret").token() == "bridge-token"
    assert len(httpx_mock.get_requests()) == 1
    assert auth_store.load() == selected


def test_rejected_credentials_stay_blocked_across_client_restarts(
    httpx_mock: HTTPXMock, tmp_path: Path
):
    path = tmp_path / "auth.json"
    httpx_mock.add_response(
        method="POST",
        url=web.BRIDGE_REFRESH_URL,
        json={"error": "invalid_client", "error_description": "Rejected credentials"},
        status_code=401,
    )
    first = client(path, "rejected-id", "rejected-secret")
    assert first.token() is None
    saved = path.read_bytes()

    store.Store(path).configure_bridge()

    assert first.token() is None
    assert client(path, "rejected-id", "rejected-secret").token() is None
    assert len(httpx_mock.get_requests()) == 1
    assert path.read_bytes() == saved


@pytest.mark.parametrize(
    ("client_id", "client_secret"),
    [("corrected-id", "rejected-secret"), ("rejected-id", "corrected-secret")],
)
def test_changing_either_credential_allows_recovery(
    httpx_mock: HTTPXMock, tmp_path: Path, client_id: str, client_secret: str
):
    path = tmp_path / "auth.json"
    httpx_mock.add_response(
        method="POST",
        url=web.BRIDGE_REFRESH_URL,
        json={"error": "invalid_client"},
        status_code=401,
    )
    assert client(path, "rejected-id", "rejected-secret").token() is None
    saved = json.loads(path.read_text())
    assert saved["credential_fingerprint"]
    assert "rejected-id" not in path.read_text()
    assert "rejected-secret" not in path.read_text()

    httpx_mock.add_response(
        method="POST",
        url=web.BRIDGE_REFRESH_URL,
        json={"access_token": "recovered-token", "token_type": "Bearer"},
    )
    assert client(path, client_id, client_secret).token() == "recovered-token"
    assert len(httpx_mock.get_requests()) == 2
    assert json.loads(path.read_text()) == {
        "version": 1,
        "mode": "bridge",
        "state": "configured",
    }
    assert store.Store(path).load() is not None


def test_legacy_rejection_retries_once_then_remembers_credentials(
    httpx_mock: HTTPXMock, tmp_path: Path
):
    path = tmp_path / "auth.json"
    auth_store = store.Store(path)
    assert auth_store.compare_and_set(
        None, state.PermanentError(mode="bridge", error_code="invalid_client")
    )
    httpx_mock.add_response(
        method="POST",
        url=web.BRIDGE_REFRESH_URL,
        json={"error": "invalid_client"},
        status_code=401,
    )

    assert client(path, "client-id", "client-secret").token() is None
    assert json.loads(path.read_text())["credential_fingerprint"]
    assert client(path, "client-id", "client-secret").token() is None
    assert len(httpx_mock.get_requests()) == 1


def test_new_rejection_replaces_fingerprint_and_blocks_new_credentials(
    httpx_mock: HTTPXMock, tmp_path: Path
):
    path = tmp_path / "auth.json"
    httpx_mock.add_response(
        method="POST",
        url=web.BRIDGE_REFRESH_URL,
        json={"error": "invalid_client"},
        status_code=401,
    )
    httpx_mock.add_response(
        method="POST",
        url=web.BRIDGE_REFRESH_URL,
        json={"error": "invalid_client"},
        status_code=401,
    )
    assert client(path, "client-id", "old-secret").token() is None
    previous = json.loads(path.read_text())["credential_fingerprint"]

    assert client(path, "client-id", "new-secret").token() is None
    assert json.loads(path.read_text())["credential_fingerprint"] != previous
    assert client(path, "client-id", "new-secret").token() is None
    assert len(httpx_mock.get_requests()) == 2


def test_transient_failure_after_config_change_preserves_previous_rejection(
    httpx_mock: HTTPXMock,
    tmp_path: Path,
):
    path = tmp_path / "auth.json"
    httpx_mock.add_response(
        method="POST",
        url=web.BRIDGE_REFRESH_URL,
        json={"error": "invalid_client"},
        status_code=401,
    )
    assert client(path, "client-id", "old-secret").token() is None
    saved = path.read_bytes()
    httpx_mock.add_response(
        method="POST",
        url=web.BRIDGE_REFRESH_URL,
        json={"error": "temporarily_unavailable"},
        status_code=400,
    )
    httpx_mock.add_response(
        method="POST",
        url=web.BRIDGE_REFRESH_URL,
        json={"error": "temporarily_unavailable"},
        status_code=400,
    )

    changed = client(path, "client-id", "new-secret")
    assert changed.token() is None
    assert changed.token() is None
    assert len(httpx_mock.get_requests()) == 3
    assert path.read_bytes() == saved


def test_clearing_authorization_removes_rejected_credential_fingerprint(
    httpx_mock: HTTPXMock, tmp_path: Path
):
    path = tmp_path / "auth.json"
    httpx_mock.add_response(
        method="POST",
        url=web.BRIDGE_REFRESH_URL,
        json={"error": "invalid_client"},
        status_code=401,
    )
    assert client(path, "client-id", "client-secret").token() is None

    store.Store(path).clear()

    assert json.loads(path.read_text()) == {
        "version": 1,
        "mode": "bridge",
        "state": "cleared",
    }
