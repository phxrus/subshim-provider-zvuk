# subshim-provider-zvuk

Zvuk (SberZvuk) music provider for [subshim](https://github.com/phxrus/subshim).

A Subsonic-compatible gateway that lets Subsonic clients (Symfonium, DSub,
Feishin, substreamer, …) play music from Zvuk. This package is a separate,
installable distribution that registers a `MusicProvider` subclass in the
`subshim.providers` entry-point group.

The Zvuk implementation searches and resolves tracks, albums and artists,
supports page-aware search offsets, builds an artist list from the editorial
album pool, streams audio, serves cover art, returns lyrics, reads and mutates
playlists, lists/likes favourite tracks and builds similar-songs radio using
`zvuk-music[async]==0.6.6`. The package is **not** a scaffold and does not
raise `NotImplementedError`.

## Implemented features

Declared in `ZvukProvider.capabilities`:

| Capability | What it does |
|---|---|
| `search` | Search Zvuk tracks by query (`search`), plus combined tracks/artists/albums (`search_all`). |
| `search_offsets` | Page-aware combined search via `search_page` with separate track, artist and album counts and offsets. |
| `get_track` | Get a single track by Zvuk ID, including artists, release, duration, explicit flag and artwork. |
| `get_album` | Get an album (release) with its tracks by Zvuk ID. |
| `get_artist` | Get an artist with releases, album counts and track counts by Zvuk ID. |
| `stream` | Open a quality-aware audio stream for a track (direct CDN URL with browser headers). |
| `cover_art` | Fetch cover art bytes for `zvuk:cover:<src>` ids (and expanded cover URLs). |
| `lyrics` | Get track lyrics: synced LRC lines with start offsets, or plain text fallback. |
| `playlists` | List user and editorial playlists and fetch a single playlist with paged tracks; optional `create_playlist`/`update_playlist`/`delete_playlist` overrides (see below). |
| `library_tracks` | Build the artist list with album counts from the editorial album pool via `get_all_artists`. |
| `starred` | List liked tracks (`get_starred`) and add/remove likes (`star`/`unstar`) on tracks. |
| `similar_songs` | Get radio tracks for an `artist:`/`album:`/`track:`/`song:` id via Zvuk's two-artist synthesis playlist. |

Per ADR-0033, `PLAYLISTS` declares only the read methods (`get_playlists`,
`get_playlist`). Playlist mutations use the base provider's optional
`create_playlist`, `update_playlist` and `delete_playlist` overrides, gated on
`PLAYLISTS` plus a provider override; no new capability (such as `WRITE`/
`DELETE`) is declared.

Album listing (`get_album_list`, used by Subsonic `getAlbumList2`) is a
provider override rather than a declared capability; it needs no new
`ProviderFeature`.

## Real Zvuk API compatibility

- **Authentication**: a manual Zvuk token (`X-Auth-Token`) is configured via
  `token`, `extra.token` or `SUBSHIM_ZVUK_TOKEN`. No OAuth/QR login flow is
  implemented. The token is never logged by the provider.
- **Search**: `search` returns tracks only; `search_all` returns combined
  tracks, artists and albums. `search_page` honors separate track, artist and
  album counts and offsets. It always requests `limit=100` (the server maximum)
  and slices the first deterministic result window locally, so nearby pages do
  not duplicate rows. Offsets beyond that window follow the per-kind
  `page.cursor` (`trackCursor`, `artistsCursor`, `releasesCursor`,
  `playlistsCursor`), dedupe by id and cap the walk at 50 pages. Zvuk's
  `page.total` is inconsistent and ignored; upstream ranking and cursor pages
  can reorder or drop results, so deep offsets may return fewer items than
  requested. Core `SearchResult` has no playlist section, so playlists are
  pageable only through the raw `ZvukAPI.search_block` helper.
- **Search count enrichment**: `search_all` enriches its album results by
  fetching full releases with `get_releases` (ids deduped in the request) and
  mapping each full release to an album, so track counts and tracks are
  populated; fetched albums are memoized under `album:<id>` for 900 s in the
  bounded cache. Missing ids and release-fetch failures fall back to the raw
  search entry without failing the search. Artist results are enriched with
  `get_artists(ids, with_releases=True)` so `album_count` is populated; they
  are not memoized under `artist:<id>`. `search_page` is unchanged.
- **Search limit cap**: all search paths clip the request `limit` to Zvuk's
  server maximum of 100 (`ZVUK_SEARCH_MAX_LIMIT`), so clients that ask for
  more results (for example `albumCount=500`) still receive results instead of
  a rejected request; local slicing still honors the requested count.
- **Track metadata**: `get_track` fills the genre and track number from the
  track's full release when the track payload lacks them. Zvuk does not return
  `position`, so the track number is the 1-based index in release track order.
  Full releases are fetched once per id and memoized for 900 s in a bounded
  cache; a failed release fetch leaves the fields empty without failing the
  track lookup.
- **zvuk-music 0.6.6 search workaround**: `ClientAsync.search` sends
  `withTracks`/`withArtists`/... instead of the `$tracks`/`$artists`/...
  variables declared by the bundled `search.graphql`, and misspells the
  artist/release/playlist cursor variables. The provider calls the bundled
  GraphQL transport directly (`ZvukAPI.search_block`) with the declared
  variable and cursor names, then parses the response with the library's
  search models.
- **Library**: Zvuk has no full-catalog artist listing. `get_all_artists`
  builds the artist list from the editorial album pool: it groups
  `_editorial_albums()` by `album.artist_id` in appearance order, fetches the
  unique artists with `get_artists(raw_ids, with_releases=True)` and converts
  them with `_to_artist` (so album counts come from their releases). Artists
  missing from the response, or all artists when the lookup fails, fall back
  to an `Artist` with the album's artist name and `album_count=1`. The result
  is memoized under `editorial:artists` for 900 s in the bounded cache. This
  is derived from the editorial playlists, not the full Zvuk catalog.
- **Starred**: `get_starred` returns the complete liked-track list from the
  user's collection as full `Track` objects with stable `zvuk:<id>` ids.
  Zvuk's `get_liked_tracks` returns ids only, so the provider resolves them
  via `get_tracks` in batches of 50 and skips missing/unavailable tracks.
  `star` and `unstar` call `like_track`/`unlike_track` with the raw track id
  and are idempotent: liking an already-liked track (or unliking a
  not-liked one) is a no-op and does not raise. Writes were verified against a
  dedicated test account by liking an unliked track, reading it back and
  restoring the original liked id set.
- **Streams**: `open_stream` gets direct stream URLs from `get_stream_urls`.
  Default quality is `high` (MP3 fallback to `mid`); `mid`/`low` select the
  `mid` stream; `lossless`/`flac` first select `flac` and fall back to `high`
  then `mid`. Only the non-DRM `stream.flac` URL is used — `flacdrm` is never
  selected. Zvuk serves this FLAC-in-MP4 stream with content type `audio/mp4`
  (the provider reports that content type on the `StreamHandle`).
- **HTTP headers**: API calls and media fetches send a browser User-Agent,
  Accept, Accept-Language and Origin to avoid anti-bot challenges. Stream
  fetches also send Referer (`https://zvuk.com/`) and no token; cover fetches
  send neither a token nor Referer (both get HTTP 403 on covers, and a cover
  fetch works without a configured token).
- **Covers**: cover references are `zvuk:cover:<src>`; the `{size}`
  placeholder in Zvuk cover URLs is resolved to `size=1000x1000` when the id
  is emitted, so cached ids and cache keys are concrete. Raw ids that still
  contain `{size}` and legacy base64-encoded `zvuk:cover:<base64>` ids are
  accepted and resolved to the same size on fetch; relative paths are resolved
  against `https://zvuk.com` and only `zvuk.com` and `*.zvuk.com` hosts are
  accepted. A `size=1000x1000` query parameter is set. HTTP 400/403/404 cover
  responses return `None`.
- **Playlists**: `get_playlists` combines user playlists and editorial
  playlists (user ids first, then editorial, deduped). A missing source does
  not fail the other one.
- **Album lists**: Zvuk has no fresh-releases source, so `get_album_list`
  builds a pool from the editorial playlists: it reads the editorial playlist
  ids, takes up to 50 tracks per playlist, dedupes `release["id"]` values in
  encounter order (capped at 120 unique releases) and fetches full releases in
  batches of 50. The album pool is memoized under `editorial:albums` for 900 s
  in the bounded cache. `random` shuffles a local copy, `newest`/`recent`/
  `byYear` sort by release year descending, and `alphabeticalByName`/
  `alphabeticalByArtist` sort case-insensitively; other list types return
  `[]`. A failed playlist or release chunk is skipped without memoizing a
  partial pool.
- **Similar songs / radio**: `get_similar_songs(item_id, *, count=50)` accepts
  `artist:<id>`, `album:<id>`, `track:<id>` and `song:<id>` external ids (an
  optional leading `zvuk:` is stripped; `song:` is an alias for `track:`).
  The second artist is resolved from the seed artist's `related_artists`
  (first different id), or else from searching the artist name and taking the
  first different artist (search limit 10). A synthesis playlist is requested
  with `synthesis_playlist_build(first, second)`; the underlying GraphQL
  operation (`synthesisPlaylistBuild`) is a read-only `query`, so the playlist
  is ephemeral and is never persisted as a user-visible playlist — the
  provider makes no `delete_playlist` cleanup call. Tracks are read with
  `get_playlist_tracks(id, limit=min(50, count), offset=0)`, converted
  directly without per-track lookups, deduped and capped at `count`.
  `artist:` returns the synthesis tracks; `album:` returns the album's own
  tracks first and tops up with synthesis tracks (or returns only the own
  tracks when no second artist or lookup fails); `track:`/`song:` resolves the
  track, follows the album path with the seed excluded and falls back to the
  artist path if the album yields nothing. The second-artist lookup and
  synthesis tracks are memoized for 900 s in the bounded cache
  (`similar-artist:<id>` and `synthesis:<first>:<second>`; a later call with a
  larger `count` refetches the synthesis playlist). `count <= 0`, malformed
  ids and unknown kind prefixes return `[]` without API calls; upstream errors
  degrade gracefully instead of raising.
- **Playlist mutations**: `create_playlist` accepts optional `song_ids`,
  strips `zvuk:`/`song:`/`track:` prefixes to raw track ids, calls Zvuk
  `create_playlist(name, track_ids=...)` (empty lists and duplicate names are
  allowed), reads the new playlist back via `get_playlist` and returns the
  canonical `zvuk:<id>` `Playlist` with entries. `update_playlist` reads the
  current ordered raw track list first and computes a full replacement list
  from the add/remove/index operations (track and playlist ids are
  normalized), then calls Zvuk `update_playlist(id, full_track_ids, name=...)`;
  Zvuk replaces the whole track list, so removals and inserts are applied
  locally before the single call. Renaming uses `name`; the playlist
  visibility is preserved because `is_public` is not passed. Zvuk's update
  mutation has no description field, so `comment` is intentionally ignored
  (not stored and does not raise). `delete_playlist` calls Zvuk
  `delete_playlist`. For update/delete on an unknown playlist Zvuk's
  `GraphQLError("Playlist not found")` maps to core
  `SubsonicError(70, "Playlist not found")`, so the Subsonic endpoint returns
  code 70 instead of 500. Live probes on a dedicated test account verified
  duplicate playlist names and create/add/update/rename/delete, restoring the
  baseline afterwards.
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
- **Signed URLs**: the provider itself never logs the token or signed stream
  URLs. Note that `httpx`'s own INFO logging can include request URLs when the
  root logger is set to DEBUG; keep application logging at WARNING in
  production.
- **Live smoke**: `scripts/live_smoke.py` is a standalone, token-gated live
  check that runs in a plain venv with the package installed. It reads the
  token from `SUBSHIM_ZVUK_TOKEN` and exercises plugin load/capabilities,
  search and `search_page` windows, track/album/artist lookups, stream opening
  (first chunk only), cover fetching without a token header, lyrics, playlist
  list/read, `get_all_artists`, and `get_starred` (count only). It prints
  `PASS`/`FAIL` lines, exits nonzero on failure, redacts the token and signed
  URLs, paces requests, and aborts on 429/418 instead of retrying in a loop.
  The default run is read-only; the write check (star, read-back, unstar on an
  unliked track, restoring the original liked set) only runs with `--writes`
  or `SUBSHIM_ZVUK_LIVE_WRITES=1`.

## Configuration

The provider reads config from the subshim provider config dict:

| Key | Meaning |
|---|---|
| `token` | Zvuk `X-Auth-Token` value. Falls back to `extra.token`, then `SUBSHIM_ZVUK_TOKEN`. |
| `quality` / `extra.quality` | Default audio quality when `open_stream` receives no quality request: `high`/`320`/`mp3_320`, `mid`/`medium`/`128`/`mp3_128`, `low`, or `lossless`/`flac`. Falls back to `SUBSHIM_ZVUK_QUALITY`, then default `high`. Unknown values fail at construction. |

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

### Live smoke

Live checks require a Zvuk token and are never part of pytest or PR CI:

```bash
export SUBSHIM_ZVUK_TOKEN=your-zvuk-token
uv run python scripts/live_smoke.py
# Optional write check (mutates likes, then restores the baseline):
uv run python scripts/live_smoke.py --writes
# or: SUBSHIM_ZVUK_LIVE_WRITES=1 uv run python scripts/live_smoke.py
# Optional search query override:
uv run python scripts/live_smoke.py --query "Queen"
```

`scripts/live_smoke.py` also works in a clean venv where the built wheel is
installed. It prints one `PASS`/`FAIL`/`SKIP` line per check plus a `SUMMARY`
line and never prints the token or stream URLs.

`.github/workflows/live-smoke.yml` runs the smoke test only on
`workflow_dispatch` and a nightly `schedule`; it never runs on `pull_request`
or `push`. It needs the repository secret `SUBSHIM_ZVUK_TOKEN`. If the secret
is absent, the token step logs a clear skip message and the workflow succeeds
(exit 0), so forks and nightly runs without a secret stay green. When the
secret is present, the workflow builds the wheel, installs it into a clean
venv, and runs the read-only smoke (no write flag is passed).

## Limitations

- Zvuk's playlist update mutation does not accept a description/comment, so
  `update_playlist(..., comment=...)` is ignored rather than persisted.
- `get_all_artists` is limited to artists appearing on albums in the editorial
  playlist pool (capped at 120 albums), not every artist available in the Zvuk
  catalog.
- Search offsets past the first 100 results depend on Zvuk's cursor paging,
  which can reorder or drop results between pages; the provider dedupes rows
  and may return fewer items than requested at deep offsets.
- 0.3.0 is released; PR CI runs mocked unit/conformance tests only. Live Zvuk
  API verification is available through `scripts/live_smoke.py` and the
  dispatch/nightly `live-smoke.yml` workflow, and never runs on every PR.
- Zvuk access relies on a manually obtained token and browser-like headers;
  account-wide restrictions (subscription, unavailable tracks) surface as
  provider errors/`None` rather than being worked around.
- Similar-songs radio uses Zvuk's two-artist synthesis playlist rather than a
  per-track similarity model: results are an artist pair (related artist or
  search fallback), so an artist with no second artist yields `[]` and an
  album with no second artist yields only its own tracks. Synthesis playlists
  are ephemeral and are reused only inside the provider's memo cache.

## License

MIT
