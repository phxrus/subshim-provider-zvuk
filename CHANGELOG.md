# Changelog

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.1.0] - 2026-12-30

### Added
- Initial Zvuk (SberZvuk) provider for subshim (plugin_api v1.0) built on `zvuk-music[async]==0.6.6` with manual token auth (`token`/`extra.token`/`SUBSHIM_ZVUK_TOKEN`).
- Declared capabilities: `SEARCH`, `SEARCH_OFFSETS`, `GET_TRACK`, `GET_ALBUM`, `GET_ARTIST`, `STREAM`, `COVER_ART`, `LYRICS`, `PLAYLISTS`, `LIBRARY_TRACKS`, `STARRED`.
- Quality-aware streaming: default high MP3 with mid fallback, `LOSSLESS` requests the non-DRM `stream.flac` FLAC-in-MP4 stream (`audio/mp4`) and falls back to MP3; `flacdrm` is never selected.
- Search pagination implemented with per-type `offset + count` requests and local slicing, working around a `zvuk-music` 0.6.6 cursor-variable mismatch (ADR-0026).
- Zvuk-specific rate limiting and error handling: `ClientAsync(rate_limit=5)`, 429 `Retry-After` cooldown (fallback 60 s, cap 300 s), 418 anti-bot challenge mapped to unavailable with no retry, token never logged.
- Cover fetching with browser headers, host allowlist and `zvuk:cover:` references; synced LRC and plain lyrics; playlist reads with paged tracks; library artist hierarchy; liked-track hydration and star/unstar.
- Mocked unit and behavioural tests, testkit manifest/conformance wiring, entry-point/metadata smoke tests, README and CI workflows (Linux + Windows, build/twine check, clean-venv `subshim plugins list` smoke test, tag-based PyPI trusted publishing).

### Not implemented
- Playlist mutations (`create_playlist`/`update_playlist`/`delete_playlist` and add/remove tracks): deferred to a separately verified change.
- Similar-songs/radio endpoints.

### Notes
- Live Zvuk API verification and the first PyPI release are separate follow-up steps.
