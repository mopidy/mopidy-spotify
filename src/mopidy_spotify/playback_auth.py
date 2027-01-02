"""Authorize librespot playback and save reusable credentials.

Spotify accepts playback access tokens only from its own client IDs. This module
gets a token for the desktop client with the OAuth device authorization flow, so
the user can approve access on any device.

`spotifyaudiosrc` exchanges the token for reusable credentials and writes them to
`credentials.json`. The exchange uses a temporary directory, because the element
ignores the token if its credentials directory already has credentials. A failed
authorization leaves saved credentials unchanged.
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

import gi

from mopidy_spotify import Extension, utils
from mopidy_spotify._ext import atomic
from mopidy_spotify.oauth import device

gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import Callable

    from mopidy.config import Config
    from pydantic import SecretStr

# The client ID of Spotify's desktop app. It must be the client ID that librespot
# uses for its session, because Spotify binds the credentials to the client ID.
CLIENT_ID = "65b708073fc0480ea92a077233ca87bd"
SCOPES = ("streaming",)
CREDENTIALS_FILE = "credentials.json"
EXCHANGE_TIMEOUT = 60  # seconds


class PlaybackAuthError(Exception):
    pass


def authorize(config: Config, *, write_output: Callable[..., None] = print) -> None:
    """Ask the user to approve playback, then save reusable credentials.

    Raises:
        PlaybackAuthError: If authorization fails. Saved credentials are unchanged.
    """
    Gst.init(None)
    if Gst.ElementFactory.find("spotifyaudiosrc") is None:
        msg = "Could not find spotifyaudiosrc. Install gst-plugin-spotify."
        raise PlaybackAuthError(msg)

    session = utils.get_requests_session(config.get("proxy", {}))
    timeout = max(config.get("spotify", {}).get("timeout", 10), 1)

    try:
        credentials_dir = Extension.get_credentials_dir(config)
        # Inside the credentials directory, so that logout also removes files that
        # an interrupted authorization leaves behind.
        with tempfile.TemporaryDirectory(dir=credentials_dir) as temp_dir:
            authorization = device.request_authorization(
                session, client_id=CLIENT_ID, scopes=SCOPES, timeout=timeout
            )
            write_output("Please visit the following URL on any device:\n")
            write_output(
                authorization.verification_uri_complete
                or authorization.verification_uri
            )
            write_output(f"\nCheck that the code is {authorization.user_code}")
            write_output("Waiting for approval...")

            token = device.wait_for_token(
                session, authorization, client_id=CLIENT_ID, timeout=timeout
            )
            credentials_file = _exchange_access_token(
                token.access_token, Path(temp_dir)
            )
            atomic.write(
                credentials_dir / CREDENTIALS_FILE,
                credentials_file.read_bytes(),
                mode=0o600,
            )
    except device.DeviceAuthError as exc:
        msg = f"Playback authorization failed: {exc}"
        raise PlaybackAuthError(msg) from exc
    except OSError as exc:
        msg = f"Could not save playback credentials: {exc}"
        raise PlaybackAuthError(msg) from exc


def _exchange_access_token(token: SecretStr, credentials_dir: Path) -> Path:
    """Let `spotifyaudiosrc` exchange the token, and return the credentials file."""
    pipeline = Gst.Pipeline.new(None)
    source = Gst.ElementFactory.make("spotifyaudiosrc")
    sink = Gst.ElementFactory.make("fakesink")
    if source is None or sink is None:
        msg = "Could not create the GStreamer elements for playback authorization."
        raise PlaybackAuthError(msg)

    source.set_property("access-token", token.get_secret_value())
    source.set_property("cache-credentials", str(credentials_dir))
    pipeline.add(source)
    pipeline.add(sink)
    source.link(sink)

    try:
        pipeline.set_state(Gst.State.PLAYING)
        # The element saves the credentials before it looks for a track. No track is
        # set, so a successful login also ends with an error message. Only the
        # credentials file tells if the login succeeded.
        message = pipeline.get_bus().timed_pop_filtered(
            EXCHANGE_TIMEOUT * Gst.SECOND, Gst.MessageType.ERROR
        )
    finally:
        pipeline.set_state(Gst.State.NULL)

    credentials_file = credentials_dir / CREDENTIALS_FILE
    if credentials_file.is_file():
        return credentials_file

    if message is None:
        detail = "timeout"
    else:
        error, debug = message.parse_error()
        # The last line of the debug text has the error from librespot.
        detail = debug.splitlines()[-1] if debug else error.message
    msg = f"Could not log in to Spotify for playback: {detail}"
    raise PlaybackAuthError(msg)
