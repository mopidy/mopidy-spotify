from pathlib import Path

from mopidy.config import Config
from pydantic import SecretStr

from mopidy_spotify import Extension, status
from mopidy_spotify.oauth import store


def test_describe_uses_configured_credentials(tmp_path: Path):
    config = Config(
        {
            "core": {"data_dir": tmp_path},
            "spotify": {"client_id": "client-id", "client_secret": "client-secret"},
        }
    )

    assert status.describe(config) == (
        "Spotify Web API: configured (legacy authorization server)",
        "Spotify playback: not authorized",
    )


def test_describe_reports_invalid_web_authorization_and_stored_playback(tmp_path: Path):
    config = Config({"core": {"data_dir": tmp_path}})
    auth_store = store.Store(Extension.get_auth_state_path(config))
    auth_store.path.write_text("not-json")
    credentials_file = Extension.get_credentials_dir(config) / "credentials.json"
    credentials_file.write_text("playback-credentials")

    assert status.describe(config) == (
        "Spotify Web API: invalid authorization state",
        "Spotify playback: credential stored",
    )


def test_describe_reports_web_when_playback_path_is_blocked(tmp_path: Path):
    config = Config({"core": {"data_dir": tmp_path}})
    store.Store(Extension.get_auth_state_path(config)).persist_pkce_authorization(
        SecretStr("refresh-token")
    )
    (Extension.get_data_dir(config) / "credentials-cache").write_text("blocked")

    web_line, playback_line = status.describe(config)

    assert web_line == "Spotify Web API: authorized (PKCE)"
    assert playback_line.startswith("Spotify playback: unavailable (")


def test_describe_reports_blocked_data_dir(tmp_path: Path):
    config = Config({"core": {"data_dir": tmp_path}})
    (tmp_path / "spotify").write_text("blocked")

    web_line, playback_line = status.describe(config)

    assert web_line.startswith("Spotify Web API: unavailable (")
    assert playback_line.startswith("Spotify playback: unavailable (")
