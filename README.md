# subshim-provider-zvuk

Zvuk (SberZvuk) music provider for [subshim](https://github.com/phxrus/subshim).

A Subsonic-compatible gateway that lets Subsonic clients (Symfonium, DSub,
Feishin, substreamer, …) play music from Zvuk. This package is a separate,
installable distribution that registers a `MusicProvider` subclass in the
`subshim.providers` entry-point group.

The Zvuk implementation searches and resolves tracks, albums and artists,
streams audio, serves cover art, returns lyrics, reads playlists and the
user's library/starred tracks, and can star/unstar tracks through the Zvuk
API using `zvuk-music[async]==0.6.6`. The package is **not** a scaffold and
does not raise `NotImplementedError`.

## Implemented features

Declared in `ZvukProvider.capabilities`:

| Capability | What it does |
|---|---|
| `search` | Search Zvuk tracks by query. |
| `search_offsets` | Return independently offset slices of tracks, artists and albums (`search_page`), plus the combined `search_all` result. |
| `get_track` | Get a single track by Zvuk ID, including artists, release, duration, explicit flag and artwork. |
| `get_album` | Get an album (release) with its tracks by Zvuk ID. |
| `get_artist` | Get an artist with releases, album counts and track counts by Zvuk ID. |
| `stream` | Open a quality-aware audio stream for a track (direct CDN URL with browser headers). |
| `cover_art` | Fetch cover art bytes for `zvuk:cover:<src>` ids (and expanded cover URLs). |
| `lyrics` | Get track lyrics: synced LRC lines with start offsets, or plain text fallback. |
| `playlists` | List user playlists and fetch a single playlist with paged tracks (read-only). |
| `library_tracks` | List library artists with their releases/albums (`get_all_artists`). |
| `starred` | List liked tracks in liked order, and add/remove a track via `star`/`unstar`. |

Playlist writes (`create_playlist`, `update_playlist`, `delete_playlist`, etc.)
are not declared: this MVP is read/stream/library focused, and mutating a real
Zvuk account is deferred to a separately verified change.

## Real Zvuk API compatibility

- **Authentication**: a manual Zvuk token (`X-Auth-Token`) is configured via
  `token`, `extra.token` or `SUBSHIM_ZVUK_TOKEN`. No OAuth/QR login flow is
  implemented. The token is never logged by the provider.
- **Search**: `search` returns tracks only. `search_page` returns tracks,
  artists and albums with independent offsets. `zvuk-music` 0.6.6 sends
  `artistCursor`/`releaseCursor` while the bundled GraphQL query declares
  `$artistsCursor`/`$releasesCursor`; the provider therefore asks for
  `offset + count` items per type and slices locally (ADR-0026).
- **Streams**: `open_stream` gets direct stream URLs from `get_stream_urls`.
  Default quality is `high` (MP3 fallback to `mid`); `mid`/`low` select the
  `mid` stream; `lossless`/`flac` first select `flac` and fall back to `high`
  then `mid`. Only the non-DRM `stream.flac` URL is used — `flacdrm` is never
  selected. Zvuk serves this FLAC-in-MP4 stream with content type `audio/mp4`
  (the provider reports that content type on the `StreamHandle`).
- **HTTP headers**: API calls and media fetches send a browser User-Agent,
  Accept, Accept-Language, Origin and Referer (`https://zvuk.com/`) to avoid
  anti-bot challenges. Cover fetches also include the token; stream fetches do
  not.
- **Covers**: cover references are `zvuk:cover:<src>`; relative paths are
  resolved against `https://zvuk.com` and only `zvuk.com` and `*.zvuk.com`
  hosts are accepted. A `size=1000x1000` query parameter is set. HTTP 400/404
  cover responses return `None`.
- **Errors**: HTTP 429 (`RateLimitError`) applies a cooldown parsed from
  `Retry-After` (fallback 60 s, capped at 300 s); subsequent calls wait for the
  cooldown. HTTP 418 (`BotDetectedError` / anti-bot challenge) maps to
  `ZvukUnavailableError` with no retry. Timeouts, network failures and
  subscription/quality restrictions map to unavailable errors; unauthorized
  tokens map to `ZvukAuthError`.
- **Rate limit**: the underlying `ClientAsync` is created with
  `rate_limit=5`.
- **Lyrics**: synced LRC is parsed into timed lines (supporting multiple tags
  per line and fractional seconds); malformed or non-synced lyrics fall back
  to plain text. API errors during lyrics lookup are isolated to `None`.
- **Library / starred**: `get_all_artists` reads the collection's artists,
  loads them with releases, and hydrates releases in batches. `get_starred`
  hydrates liked track ids in order; `star`/`unstar` call `like_track`/
  `unlike_track` and raise if Zvuk does not confirm the change.
- **Signed URLs**: the provider itself never logs the token or signed stream
  URLs. Note that `httpx`'s own INFO logging can include request URLs when the
  root logger is set to DEBUG; keep application logging at WARNING in
  production.

## Configuration

The provider reads config from the subshim provider config dict:

| Key | Meaning |
|---|---|
| `token` | Zvuk `X-Auth-Token` value. Falls back to `extra.token`, then `SUBSHIM_ZVUK_TOKEN`. |
| `quality` / `extra.quality` | Default audio quality when `open_stream` receives no quality request: `high`/`320`/`mp3_320`, `mid`/`medium`/`128`/`mp3_128`, `low`, or `lossless`/`flac`. Default `high`. Unknown values fail at construction. |

Example config:

```yaml
upstreams:
  - name: zvuk
    type: zvuk
    token: your-zvuk-token
    extra:
      quality: high
```

The provider id is `zvuk`, its display name is `Zvuk`, and the entry point is
`zvuk = subshim_provider_zvuk.provider:ZvukProvider`, so `subshim plugins list`
shows it under that id once installed.

## Install

Install alongside subshim:

```bash
pip install subshim-provider-zvuk
```

The distribution depends on `subshim>=1.3.0` (plugin_api v1.0),
`zvuk-music[async]==0.6.6` and `httpx>=0.27.0`, and declares the
`subshim-plugin-api-1` extra.

## Development checks

```bash
uv sync --all-extras
uv run ruff check .
uv run ruff format --check .
uv run mypy .
uv run pytest -q -o addopts=''
uv run pytest --conformance -v -o addopts=''
```

CI also builds the sdist/wheel, runs `twine check`, installs the wheel into a
clean venv with subshim from PyPI and asserts `subshim plugins list` reports
the Zvuk provider as loaded, and runs the same checks on Windows.

## Limitations

- Playlist mutations are not implemented (see above).
- Live Zvuk API verification and the first PyPI release are separate follow-up
  steps; this repository ships mocked unit/conformance tests and CI checks
  only.
- Zvuk access relies on a manually obtained token and browser-like headers;
  account-wide restrictions (subscription, unavailable tracks) surface as
  provider errors/`None` rather than being worked around.
- Similar-songs / radio endpoints are not implemented.

## License

MIT
