from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, ClassVar, cast, override

import pykka
from mopidy import backend
from mopidy.types import UriScheme

from mopidy_spotify import Extension, library, playlists, web
from mopidy_spotify.oauth import providers, store
from mopidy_spotify.oauth.source import SpotifyAccessTokenSource

if TYPE_CHECKING:
    from mopidy.audio import AudioProxy
    from mopidy.config import Config

    from mopidy_spotify.types import SpotifyConfig

logger = logging.getLogger(__name__)


class SpotifyBackend(pykka.ThreadingActor, backend.Backend):
    uri_schemes: ClassVar[list[UriScheme]] = [UriScheme("spotify")]

    def __init__(self, *, config: Config, audio: AudioProxy) -> None:
        super().__init__()

        self._config = config
        self._audio = audio
        self._bitrate = config["spotify"]["bitrate"]
        self._web_client = None

        self.library = library.SpotifyLibraryProvider(backend=self)
        self.playback = SpotifyPlaybackProvider(audio=audio, backend=self)
        if config["spotify"]["allow_playlists"]:
            self.playlists = playlists.SpotifyPlaylistsProvider(backend=self)
        else:
            self.playlists = None

    def on_start(self) -> None:
        self._web_client = web.SpotifyOAuthClient(
            token_source=SpotifyAccessTokenSource(
                auth_store=store.Store(Extension.get_auth_state_path(self._config)),
                pkce=providers.PkceProvider(),
                bridge=providers.BridgeProvider(
                    client_id=self._config["spotify"]["client_id"],
                    client_secret=self._config["spotify"]["client_secret"],
                ),
            ),
            proxy_config=self._config["proxy"],
        )
        self._web_client.login()

        if self.playlists is not None:
            self.playlists.refresh()


class SpotifyPlaybackProvider(backend.PlaybackProvider):
    backend: SpotifyBackend

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._cache_location = Extension.get_cache_dir(self.backend._config)
        self._credentials_dir = Extension.get_credentials_dir(self.backend._config)
        self._config = cast("SpotifyConfig", self.backend._config["spotify"])

    @override
    def on_source_setup(
        self,
        source: Any,  # Gst.Element, but want to avoid Gst imports here
    ) -> None:
        if not (self._credentials_dir / "credentials.json").is_file():
            # Playback fails after this, but the GStreamer errors do not tell why.
            logger.error(
                "Spotify playback is not authorized. "
                "Run `mopidy spotify auth playback` to authorize it."
            )

        source.set_property("bitrate", str(self._config["bitrate"]))
        # `mopidy spotify auth playback` saves the login credential here.
        source.set_property("cache-credentials", self._credentials_dir)
        if self._config["allow_cache"]:
            source.set_property("cache-files", self._cache_location)
            source.set_property("cache-max-size", self._config["cache_size"] * 1048576)
