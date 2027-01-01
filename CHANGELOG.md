# Changelog

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed
- Emitted Zvuk cover art ids now resolve the upstream `{size}` template
  placeholder to the concrete default `size=1000x1000`, so cached `coverArt`
  ids and cache keys no longer depend on an unresolved `{size}` placeholder.
  Fetching still accepts legacy raw ids containing `{size}` and legacy
  base64-encoded `zvuk:cover:<base64>` ids, resolving both to
  `size=1000x1000`; malformed ids still return `None` (item 401, PR #20).

## [0.3.1] - 2026-12-31

### Fixed
- Empty or whitespace-only queries in `search` and `search_all` now return an
  empty result without calling upstream, mirroring `search_page`; this stops
  the core `_check_upstreams` startup probe from triggering a 400 and
  `upstream_unhealthy` warning for the Zvuk provider (item 385).
- Cover resolution keeps legacy base64-encoded `zvuk:cover:<base64>` ids
  working (item 387): when the id is not a raw cover URL it is decoded as
  standard or URL-safe base64 (padded or unpadded), then validated against
  the same Zvuk host allowlist and `size=1000x1000` substitution as raw URL
  ids. Malformed base64, invalid UTF-8, non-URL payloads and non-Zvuk hosts
  return `None`, while new raw URL ids behave unchanged.
- Track `album_id`/`artist_id` are now emitted as raw upstream Zvuk ids
  instead of provider-prefixed ids (album `artist_id` remains provider-prefixed
  per the core Album contract), and `get_album`/`get_artist` accept raw, legacy
  `zvuk:<id>` and canonical `zvuk:album:<id>`/`zvuk:artist:<id>` forms, so
  core's canonical id prefixes no longer produce double-prefixed ids
  (item 386).

## [0.3.0] - 2026-12-31

### Added
- Playlist mutations via the optional provider overrides `create_playlist`,
  `update_playlist` and `delete_playlist` under the existing `PLAYLISTS`
  capability (per ADR-0033, no new capability/`WRITE`/`DELETE`):
  `create_playlist` normalizes track ids, allows empty lists and duplicate
  names, reads the playlist back and returns the canonical `zvuk:<id>`
  `Playlist`; `update_playlist` computes a full ordered track replacement from
  add/remove/index operations and renames via Zvuk's whole-list
  `update_playlist` mutation (visibility preserved, description/`comment`
  ignored because Zvuk has no such field); `delete_playlist` deletes the
  playlist. Missing playlists on update/delete (Zvuk `GraphQLError`
  `"Playlist not found"`) map to core
  `SubsonicError(70, "Playlist not found")` so the endpoint returns Subsonic
  code 70 instead of 500. Live probes verified duplicate names and
  create/add/update/rename/delete on a dedicated test account with baseline
  restored.
- Token-gated live smoke script (`scripts/live_smoke.py`) covering plugin
  load/capabilities, search/`search_page`, track/album/artist lookups, stream
  opening (first chunk only), cover fetching without a token header, lyrics,
  playlist list/read, `get_all_artists`, and `get_starred`; read-only by
  default with an opt-in `--writes`/`SUBSHIM_ZVUK_LIVE_WRITES=1` star/read-back/
  unstar baseline-restore check, redacted output, request pacing, and 429/418
  abort handling.
- `Live smoke` GitHub Actions workflow triggered only by `workflow_dispatch`
  and nightly `schedule` (never pull requests), using the `SUBSHIM_ZVUK_TOKEN`
  repository secret and skipping cleanly with exit 0 when the secret is absent;
  README documents manual runs, the write flag, and the token requirement.
- Search count enrichment: `search_all` now fetches full releases for album
  results via `get_releases` (one batch per call), converts them with
  `_to_album` so `track_count` and tracks are populated, falls back to the raw
  search entry when an id is missing or the fetch fails, and memoizes fetched
  albums under `album:<id>` for 900 s in the bounded cache. Artist results are
  enriched via `get_artists(ids, with_releases=True)` so `album_count` is
  populated; they are not memoized under `artist:<id>`. `search_page` is
  unchanged.
- `get_all_artists` now builds the artist list from the editorial album pool:
  groups `_editorial_albums()` by `album.artist_id` in appearance order,
  fetches those artists with `get_artists(raw_ids, with_releases=True)`,
  falls back to an `Artist` with `album_count=1` when an artist is missing,
  and memoizes the result under `editorial:artists` for 900 s in the bounded
  cache. Uses the existing `get_all_artists` provider hook under
  `LIBRARY_TRACKS`; no new capability is declared.
- `SIMILAR_SONGS` capability with `get_similar_songs(item_id, *, count=50)`:
  `artist:`/`album:`/`track:`/`song:` external ids (optionally `zvuk:`
  prefixed) return radio tracks via Zvuk's synthesis playlist built from the
  seed artist and a second artist resolved from `related_artists`, falling
  back to the first different artist from a search by artist name. `album:`
  returns the album's own tracks first, then tops up with synthesis tracks
  (deduped and capped); `track:`/`song:` resolve the track, follow the album
  path with the seed excluded and fall back to the artist path when the album
  yields nothing. Synthesis playlists are ephemeral
  (`synthesisPlaylistBuild` is a GraphQL `query`, not a persisted user
  playlist, so no cleanup/delete call is made), read with
  `get_playlist_tracks(limit=min(50, count), offset=0)`, and memoized under
  `similar-artist:<id>` / `synthesis:<first>:<second>` for 900 s in the
  bounded cache. Missing second artists, malformed ids/unknown kinds and
  upstream failures degrade to empty results or the album's own tracks.
- `get_album_list` (Subsonic `getAlbumList2`) backed by an editorial playlist
  pool: collects release ids from the editorial playlists (up to 50 tracks per
  playlist, deduped in encounter order, capped at 120), fetches full releases
  in batches of 50 and memoizes the album pool under `editorial:albums` for
  900 s in the bounded cache. `random` shuffles a local copy,
  `newest`/`recent`/`byYear` sort by release year descending,
  `alphabeticalByName`/`alphabeticalByArtist` sort case-insensitively, and
  other list types return an empty list. Failed playlist or release chunks are
  skipped without memoizing a partial pool. No new capability is declared.

### Changed
- `get_all_artists` no longer builds its hierarchy from the user's liked
  artists/releases/tracks; the collection-based implementation was replaced by
  the editorial album pool above so clients such as Feishin's `getArtists.view`
  show artists and albums even when the account has no likes.
- Search requests are capped at Zvuk's server maximum `limit=100` in every
  search path (`search`, `search_all`, `search_page`/`search_block` and raw
  `ZvukAPI.search`/`search_block`). Larger client limits (such as
  `albumCount=500`) are clipped to 100 instead of failing with a rejected
  request; `search_page` keeps its local slicing and cursor logic.

### Fixed
- `get_track` now fills the genre and 1-based release-order track number from
  the track's full release (memoized under `rel:<id>` with a 900 s TTL and
  bounded cache size) when the track payload has no genre or track number, so
  downloads carry ID3 `TCON` and `TRCK`. Release-fetch failures degrade
  gracefully and leave the missing fields empty.

## [0.2.0] - 2026-12-30

### Added
- `STARRED` capability with `get_starred`, `star` and `unstar`: `get_starred` returns the complete liked-track list as full `Track` objects with stable `zvuk:<id>` ids, resolving the id-only `get_liked_tracks` response through batched `get_tracks` calls (50 per batch, missing/unavailable tracks skipped, duplicates removed). `star`/`unstar` call `like_track`/`unlike_track` with raw track ids and are idempotent (liking an already-liked or unliking a not-liked track does not raise; API errors propagate). Liked artists stay readable through the collection; writes were verified on a dedicated test account with state restored.
- `SEARCH_OFFSETS` capability with `search_page`: honors track, artist and album counts and offsets, requests the server maximum `limit=100` and slices the first deterministic window locally; deeper offsets follow per-kind cursors with id deduplication and ignore Zvuk's inconsistent `page.total`. Adds `ZvukAPI.search_block`, which works around zvuk-music 0.6.6 sending wrong search variables/cursor names by calling the bundled `search.graphql` through the client's GraphQL transport with the declared variable names (`tracks`/`artists`/`releases`/`playlists` and `trackCursor`/`artistsCursor`/`releasesCursor`/`playlistsCursor`). Raw playlist search paging is supported through `search_block`; core `SearchResult` has no playlist section.
- `LIBRARY_TRACKS` capability with `get_all_artists`: builds artist → albums → tracks from the user's Zvuk collection (liked artists and their discographies, liked releases, liked tracks), batches `get_releases`/`get_tracks` requests (50 per batch), merges liked tracks into release albums and pages artist releases beyond 100 with `releases_offset` (bounded to 50 pages). Because Zvuk has no catalog artist listing, the library is the user's collection/likes, not the full catalog; the README and provider docstring note this limitation.

### Changed
- Cover fetches no longer send `X-Auth-Token` (the cover CDN returns HTTP 403 with it); cover HTTP 403 now maps to `None`.
- `get_playlists` now includes editorial playlists (user playlists first, then editorial, deduped) in addition to user playlists.
- Reduced declared capabilities to `SEARCH`, `GET_TRACK`, `GET_ALBUM`, `GET_ARTIST`, `STREAM`, `COVER_ART`, `LYRICS`, `PLAYLISTS`, plus the newly verified `SEARCH_OFFSETS` and `LIBRARY_TRACKS`; removed out-of-MVP starred/unstar code and tests.
- Cover fetches no longer send the root `Referer` (which returns HTTP 403); stream fetches keep the verified CDN headers.
- Added `SUBSHIM_ZVUK_QUALITY` environment fallback for the default stream quality.
- Added strict mypy configuration.

### Fixed
- `get_playlists` now accepts integer ids (including editorial ids returned as ints by `zvuk-music`) and object `.id` values, normalizing them to strings while deduping; malformed ids are skipped without crashing.

## [0.1.0] - 2026-12-30

### Added
- Initial Zvuk (SberZvuk) provider for subshim (plugin_api v1.0) built on `zvuk-music[async]==0.6.6` with manual token auth (`token`/`extra.token`/`SUBSHIM_ZVUK_TOKEN`).
- Declared capabilities: `SEARCH`, `GET_TRACK`, `GET_ALBUM`, `GET_ARTIST`, `STREAM`, `COVER_ART`, `LYRICS`, `PLAYLISTS`.
- Quality-aware streaming: default high MP3 with mid fallback, `LOSSLESS` requests the non-DRM `stream.flac` FLAC-in-MP4 stream (`audio/mp4`) and falls back to MP3; `flacdrm` is never selected.
- Zvuk-specific rate limiting and error handling: `ClientAsync(rate_limit=5)`, 429 `Retry-After` cooldown (fallback 60 s, cap 300 s), 418 anti-bot challenge mapped to unavailable with no retry, token never logged.
- Cover fetching with browser headers without the root Referer, host allowlist and `zvuk:cover:` references; synced LRC and plain lyrics; playlist reads with paged tracks.
- Mocked unit and behavioural tests, testkit manifest/conformance wiring, entry-point/metadata smoke tests, README and CI workflows (Linux + Windows, build/twine check, clean-venv `subshim plugins list` smoke test, tag-based PyPI trusted publishing).

### Not implemented
- Playlist mutations (`create_playlist`/`update_playlist`/`delete_playlist` and add/remove tracks): deferred to a separately verified change.
- Similar-songs/radio endpoints.

### Notes
- Live Zvuk API verification and the first PyPI release are separate follow-up steps.
