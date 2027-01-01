import stat
from pathlib import Path
from unittest import mock

import pytest
from mopidy.config import Config
from pydantic import SecretStr

from mopidy_spotify import Extension, playback_auth
from mopidy_spotify.oauth import device
from mopidy_spotify.oauth.tokens import OAuthTokenResponse


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return Config({"core": {"data_dir": tmp_path}})


@pytest.fixture
def credentials_dir(config: Config) -> Path:
    return Extension.get_credentials_dir(config)


@pytest.fixture(autouse=True)
def device_flow():
    """By default, the user approves the code."""
    with (
        mock.patch.object(device, "request_authorization") as request_authorization,
        mock.patch.object(device, "wait_for_token") as wait_for_token,
    ):
        request_authorization.return_value = device.DeviceAuthorization(
            device_code=SecretStr("secret-device-code"),
            user_code="ABCDEF",
            verification_uri="https://spotify.com/pair",
            verification_uri_complete="https://spotify.com/pair?code=ABCDEF",
            expires_in=3599,
        )
        wait_for_token.return_value = OAuthTokenResponse(
            access_token=SecretStr("secret-token"),
            token_type="Bearer",  # noqa: S106
        )
        yield mock.Mock(
            request_authorization=request_authorization,
            wait_for_token=wait_for_token,
        )


@pytest.fixture(autouse=True)
def gst():
    with mock.patch.object(playback_auth, "Gst") as gst:
        gst.SECOND = 1
        yield gst


@pytest.fixture
def source(gst: mock.Mock) -> mock.Mock:
    """The element that exchanges the token. By default, the login succeeds."""
    source = mock.Mock()
    gst.ElementFactory.make.side_effect = lambda name: (
        source if name == "spotifyaudiosrc" else mock.Mock()
    )

    def set_state(state: object) -> None:
        if state is gst.State.PLAYING:
            properties = dict(call.args for call in source.set_property.mock_calls)
            path = Path(properties["cache-credentials"]) / "credentials.json"
            path.write_text("new-credentials")

    gst.Pipeline.new.return_value.set_state.side_effect = set_state
    return source


@pytest.fixture
def failing_login(gst: mock.Mock, source: mock.Mock) -> mock.Mock:
    pipeline = gst.Pipeline.new.return_value
    pipeline.set_state.side_effect = None
    message = pipeline.get_bus.return_value.timed_pop_filtered.return_value
    message.parse_error.return_value = (
        mock.Mock(message="Could not get/set settings"),
        "imp.rs(252): create ():\nLogin failed with reason: Bad credentials",
    )
    return pipeline


def test_authorize_replaces_credentials(
    config: Config,
    credentials_dir: Path,
    source: mock.Mock,
    capsys: pytest.CaptureFixture[str],
):
    credentials_file = credentials_dir / "credentials.json"
    credentials_file.write_text("old-credentials")

    playback_auth.authorize(config)

    source.set_property.assert_any_call("access-token", "secret-token")
    assert credentials_file.read_text() == "new-credentials"
    assert stat.S_IMODE(credentials_file.stat().st_mode) == 0o600
    assert list(credentials_dir.iterdir()) == [credentials_file]

    output = capsys.readouterr().out
    assert "https://spotify.com/pair?code=ABCDEF" in output
    assert "secret" not in output


def test_authorize_reports_missing_approval(
    config: Config, credentials_dir: Path, device_flow: mock.Mock
):
    device_flow.wait_for_token.side_effect = device.DeviceAuthError("denied")

    with pytest.raises(
        playback_auth.PlaybackAuthError, match="Playback authorization failed: denied"
    ):
        playback_auth.authorize(config)

    assert list(credentials_dir.iterdir()) == []


def test_authorize_keeps_credentials_when_login_fails(
    config: Config, credentials_dir: Path, gst: mock.Mock, failing_login: mock.Mock
):
    credentials_file = credentials_dir / "credentials.json"
    credentials_file.write_text("old-credentials")

    with pytest.raises(
        playback_auth.PlaybackAuthError,
        match="playback: Login failed with reason: Bad credentials",
    ):
        playback_auth.authorize(config)

    assert credentials_file.read_text() == "old-credentials"
    assert list(credentials_dir.iterdir()) == [credentials_file]
    assert failing_login.set_state.mock_calls[-1] == mock.call(gst.State.NULL)


def test_exchange_reports_timeout(tmp_path: Path, failing_login: mock.Mock):
    failing_login.get_bus.return_value.timed_pop_filtered.return_value = None

    with pytest.raises(playback_auth.PlaybackAuthError, match="timeout"):
        playback_auth._exchange_access_token(SecretStr("secret-token"), tmp_path)


def test_authorize_requires_plugin_before_approval(
    config: Config, gst: mock.Mock, device_flow: mock.Mock
):
    gst.ElementFactory.find.return_value = None

    with pytest.raises(playback_auth.PlaybackAuthError, match="gst-plugin-spotify"):
        playback_auth.authorize(config)

    device_flow.request_authorization.assert_not_called()


def test_authorize_reports_blocked_credentials_path(
    config: Config, device_flow: mock.Mock
):
    (Extension.get_data_dir(config) / "credentials-cache").write_text("blocked")

    with pytest.raises(playback_auth.PlaybackAuthError, match="Could not save"):
        playback_auth.authorize(config)

    device_flow.request_authorization.assert_not_called()
