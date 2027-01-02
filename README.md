# mopidy-spotify

[![Latest PyPI version](https://img.shields.io/pypi/v/mopidy-spotify)](https://pypi.org/p/mopidy-spotify)
[![CI build status](https://img.shields.io/github/actions/workflow/status/mopidy/mopidy-spotify/ci.yml)](https://github.com/mopidy/mopidy-spotify/actions/workflows/ci.yml)
[![Test coverage](https://img.shields.io/codecov/c/gh/mopidy/mopidy-spotify)](https://codecov.io/gh/mopidy/mopidy-spotify)

[Mopidy](https://mopidy.com/) extension for playing music from [Spotify](https://www.spotify.com/).

## Status

> [!WARNING]
> Spotify now requires two separate approvals: one for your library and search,
> and one for playback. To set up both, follow the steps under
> [Configuration](#configuration). If search, your library, or playback has
> stopped working, see [If it stops working](#if-it-stops-working).

Mopidy-Spotify currently has no support for the following:

- Seeking
- Gapless playback
- Volume normalization
- Saving items to My Music ([#108](https://github.com/mopidy/mopidy-spotify/issues/108))
- Podcasts ([#201](https://github.com/mopidy/mopidy-spotify/issues/201))
- Radio ([#9](https://github.com/mopidy/mopidy-spotify/issues/9))
- Spotify Connect ([#14](https://github.com/mopidy/mopidy-spotify/issues/14))

Working support for the following features is currently available:

- Playback
- Search
- Playlists (read-only)
- Top lists and Your Music (read-only)
- Lookup by URI

## Dependencies

- A Spotify Premium subscription. Mopidy-Spotify **does not** work with Spotify
  Free.

- Mopidy >= 4.0. The music server that Mopidy-Spotify extends.

- `gst-plugin-spotify`, the
  [GStreamer Rust plugin](https://gitlab.freedesktop.org/gstreamer/gst-plugins-rs)
  for Spotify playback, based on
  [librespot](https://github.com/librespot-org/librespot/).

  - **Debian 13 and Raspberry Pi OS 13:**
    [add apt.mopidy.com](https://docs.mopidy.com/stable/installation/packages/),
    and then run `sudo apt install gst-plugin-spotify`.
  - **macOS with Homebrew:** the plugin is part of the `gstreamer` package.
  - **Other systems:**
    [build the plugin from source](https://github.com/mopidy/gst-plugins-rs-build#compile-from-source).

Verify the GStreamer spotify plugin is correctly installed:

```sh
gst-inspect-1.0 spotifyaudiosrc | grep Version | awk '{print $2}'
```

## Installation

Install by running:

```sh
sudo python3 -m pip install --break-system-packages mopidy-spotify
```

See <https://mopidy.com/ext/spotify/> for alternative installation methods.

## Configuration

Mopidy-Spotify needs your approval two times: one time for your library and
search, and one time for playback. Do these steps before you start Mopidy.

The machine that runs Mopidy does not need a browser. You can run the commands
over SSH, for example on a Raspberry Pi, and open the links on any device.

If Mopidy runs as a system service, replace `mopidy` with `sudo mopidyctl` in all
commands. Otherwise, run the commands as the same user that runs Mopidy.

1. Give access to your library and search (the Spotify Web API):

   ```sh
   mopidy spotify auth webapi
   ```

   Open the link and approve access. Then copy the result from the browser and
   paste it into the terminal where you ran the command.

2. Give access to playback:

   ```sh
   mopidy spotify auth playback
   ```

   Open the link and approve access. The command finishes by itself.

3. Check the result:

   ```sh
   mopidy spotify auth status
   ```

   If both steps were successful, the output is:

   ```text
   Spotify Web API: authorized (PKCE)
   Spotify playback: credential stored
   ```

   The command checks only what is saved on your machine. It does not check if
   Spotify still accepts it.

4. Start Mopidy.

To remove all saved access, run `mopidy spotify logout`.

See the [authentication docs](docs/authentication.md) for more details, for example
how to [save access in a keyring](docs/authentication.md#refresh-token-storage).

### If it stops working

- **Search, playlists, or your library fail:** do step 1 again, and then
  restart Mopidy. Spotify ends this access
  [after six months](https://developer.spotify.com/blog/2026-06-18-refresh-token-expiration),
  so you must do this at least two times a year.
- **Playback fails:** do step 2 again.

### Migrating from the old setup

Stop Mopidy, remove these settings from the `[spotify]` section of your
configuration, and follow the steps above:

- `username` and `password`: Spotify stopped accepting these for playback in
  August 2024.
- `client_id` and `client_secret`: Not required since January 2027. These still
  work for library and search, but they depend on the legacy authorization server,
  which is run by a Mopidy maintainer. To continue to use them, see
  [provider selection](docs/authentication.md#provider-selection). Playback always
  needs step 2.

### Configuration values

The following configuration values are available:

- `spotify/enabled`: If the Spotify extension should be enabled or not.
  Defaults to `true`.

- `spotify/client_id`: Client ID for the legacy authorization server. We recommend
  removing this setting and following the steps above.

- `spotify/client_secret`: Client secret for the legacy authorization server. We
  recommend removing this setting and following the steps above.

- `spotify/bitrate`: Audio bitrate in kbps. `96`, `160`, or `320`.
  Defaults to `160`.

- `spotify/volume_normalization`: Currently has no effect, because volume
  normalization is not supported. Defaults to `true`.

- `spotify/timeout`: Seconds before giving up waiting for search results,
  etc. Defaults to `10`.

- `spotify/allow_cache`: Whether to allow caching. The cache is stored in a
  "spotify" directory within Mopidy's `core/cache_dir`. Defaults to `true`.

- `spotify/cache_size`: Maximum cache size in MiB. Set to `0` for
  unlimited. Defaults to `8192`.

- `spotify/allow_playlists`: Whether or not playlists should be exposed.
  Defaults to `true`.

- `spotify/search_album_count`: Maximum number of albums returned in search
  results. Number between 0 and 50. Defaults to 20.

- `spotify/search_artist_count`: Maximum number of artists returned in search
  results. Number between 0 and 50. Defaults to 10.

- `spotify/search_track_count`: Maximum number of tracks returned in search
  results. Number between 0 and 50. Defaults to 50.

- `spotify/username`: Deprecated since v5.0.0. Please remove from your
  configuration file.

- `spotify/password`: Deprecated since v5.0.0. Please remove from your
  configuration file.

## Project resources

- [Source code](https://github.com/mopidy/mopidy-spotify)
- [Issues](https://github.com/mopidy/mopidy-spotify/issues)
- [Releases](https://github.com/mopidy/mopidy-spotify/releases)
- [Authentication architecture](docs/authentication.md)

## Development

### Set up development environment

Clone the repo, e.g. using [gh](https://cli.github.com/):

```sh
gh repo clone mopidy/mopidy-spotify
```

Enter the directory, and install dependencies using [uv](https://docs.astral.sh/uv/):

```sh
cd mopidy-spotify/
uv sync
```

### Running tests

To run all tests and linters in isolated environments, use
[tox](https://tox.wiki/):

```sh
tox
```

To only run tests, use [pytest](https://pytest.org/):

```sh
pytest
```

To format the code, use [ruff](https://docs.astral.sh/ruff/):

```sh
ruff format .
```

To check for lints with ruff, run:

```sh
ruff check .
```

To check for type errors, use [ty](https://docs.astral.sh/ty/):

```sh
ty check
```

### Making a release

To make a release to PyPI, go to the project's [GitHub releases
page](https://github.com/mopidy/mopidy-spotify/releases)
and click the "Draft a new release" button.

In the "choose a tag" dropdown, select the tag you want to release or create a
new tag, e.g. `v0.1.0`. Add a title, e.g. `v0.1.0`, and a description of the changes.

Decide if the release is a pre-release (alpha, beta, or release candidate) or
should be marked as the latest release, and click "Publish release".

Once the release is created, the `release.yml` GitHub Action will automatically
build and publish the release to
[PyPI](https://pypi.org/project/mopidy-spotify/).

## Credits

- Original author: [Stein Magnus Jodal](https://github.com/jodal)
- Current maintainer: [Nick Steel](https://github.com/kingosticks)
- [Contributors](https://github.com/mopidy/mopidy-spotify/graphs/contributors)
