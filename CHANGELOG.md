# Changelog

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed
- Cover fetches no longer send `X-Auth-Token` (the cover CDN returns HTTP 403 with it); cover HTTP 403 now maps to `None`.
- `get_playlists` now includes editorial playlists (user playlists first, then editorial, deduped) in addition to user playlists.
- Reduced declared capabilities to `SEARCH`, `GET_TRACK`, `GET_ALBUM`, `GET_ARTIST`, `STREAM`, `COVER_ART`, `LYRICS`, `PLAYLISTS`; removed out-of-MVP `search_page`, library artist listing and starred/unstar code and tests.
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
