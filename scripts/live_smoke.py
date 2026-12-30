#!/usr/bin/env python3
"""Token-gated live smoke test for the Zvuk provider.

Read-only by default. Live writes (star -> read-back -> unstar, restoring the
original liked set) only run with ``--writes`` or
``SUBSHIM_ZVUK_LIVE_WRITES=1``. The token and signed URLs are never printed.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from importlib.metadata import entry_points

from subshim.core.models import Album, Artist, Playlist, Quality, Track
from subshim.core.provider import ProviderFeature

from subshim_provider_zvuk.api import (
    ZvukAuthError,
    ZvukRateLimitError,
    ZvukUnavailableError,
)
from subshim_provider_zvuk.provider import ZvukProvider

ENV_TOKEN = "SUBSHIM_ZVUK_TOKEN"  # noqa: S105 - env var name, not a secret
ENV_WRITES = "SUBSHIM_ZVUK_LIVE_WRITES"

_DEFAULT_QUERY = "Queen"
_PACING_SECONDS = 0.2
_SEARCH_LIMIT = 10
_SAMPLE_TRACKS = 3
_URL_RE = re.compile(r"https?://[^\s'\"<>]+")
_EXPECTED_CAPABILITIES = frozenset(
    {
        ProviderFeature.SEARCH,
        ProviderFeature.SEARCH_OFFSETS,
        ProviderFeature.GET_TRACK,
        ProviderFeature.GET_ALBUM,
        ProviderFeature.GET_ARTIST,
        ProviderFeature.STREAM,
        ProviderFeature.COVER_ART,
        ProviderFeature.LYRICS,
        ProviderFeature.PLAYLISTS,
        ProviderFeature.LIBRARY_TRACKS,
        ProviderFeature.STARRED,
        ProviderFeature.SIMILAR_SONGS,
    }
)


class SmokeError(RuntimeError):
    """A live smoke check failed."""


@dataclass
class SmokeState:
    tracks: list[Track] = field(default_factory=list)
    artists: list[Artist] = field(default_factory=list)
    albums: list[Album] = field(default_factory=list)
    track: Track | None = None
    album: Album | None = None
    playlists: list[Playlist] = field(default_factory=list)
    starred: list[Track] | None = None


def redact(text: str, token: str) -> str:
    if token:
        text = text.replace(token, "[redacted-token]")
    text = _URL_RE.sub("[redacted-url]", text)
    return " ".join(text.split())


def describe_exception(exc: BaseException, token: str) -> str:
    message = str(exc).strip()
    if not message:
        return type(exc).__name__
    return f"{type(exc).__name__}: {redact(message, token)}"


def _is_anti_bot(exc: BaseException) -> bool:
    message = str(exc).lower()
    return "anti-bot" in message or "418" in message


def _is_fatal(exc: BaseException) -> bool:
    return (
        isinstance(exc, (ZvukRateLimitError, ZvukAuthError))
        or isinstance(exc, ZvukUnavailableError)
        and _is_anti_bot(exc)
    )


class Pacer:
    """Keep top-level checks at least 0.2s apart (5 req/s cap)."""

    def __init__(self, interval: float) -> None:
        self._interval = interval
        self._last = 0.0

    async def wait(self) -> None:
        now = time.monotonic()
        delay = self._last + self._interval - now
        if delay > 0:
            await asyncio.sleep(delay)
        self._last = time.monotonic()


class SmokeRunner:
    def __init__(self, *, token: str, pacer: Pacer) -> None:
        self._token = token
        self._pacer = pacer
        self.passed = 0
        self.failed = 0
        self.aborted = False

    async def step(self, name: str, func: Callable[[], Awaitable[str]]) -> bool:
        if self.aborted:
            return False
        await self._pacer.wait()
        try:
            detail = await func()
        except ZvukRateLimitError as exc:
            self.failed += 1
            self.aborted = True
            print(
                f"FAIL {name}: rate limited retry_after={exc.retry_after}",
                flush=True,
            )
            return False
        except ZvukAuthError as exc:
            self.failed += 1
            self.aborted = True
            print(
                f"FAIL {name}: {describe_exception(exc, self._token)}",
                flush=True,
            )
            return False
        except Exception as exc:
            self.failed += 1
            if _is_fatal(exc):
                self.aborted = True
            print(
                f"FAIL {name}: {describe_exception(exc, self._token)}",
                flush=True,
            )
            return False
        self.passed += 1
        print(f"PASS {name}: {redact(detail, self._token)}", flush=True)
        return True


async def check_plugin_capabilities(provider: ZvukProvider) -> str:
    matches = [
        ep for ep in entry_points(group="subshim.providers") if ep.name == "zvuk"
    ]
    if not matches:
        raise SmokeError("entry point 'zvuk' not found in subshim.providers")
    loaded = matches[0].load()
    if loaded is not ZvukProvider:
        raise SmokeError("entry point 'zvuk' did not load ZvukProvider")
    if provider.id != "zvuk":
        raise SmokeError("provider id is not 'zvuk'")
    missing = _EXPECTED_CAPABILITIES - ZvukProvider.capabilities
    if missing:
        names = ", ".join(sorted(feature.name for feature in missing))
        raise SmokeError(f"missing capabilities: {names}")
    return f"entry_point=loaded capabilities={len(ZvukProvider.capabilities)}"


async def check_search(provider: ZvukProvider, state: SmokeState, query: str) -> str:
    tracks = await provider.search(query, limit=_SEARCH_LIMIT)
    if not tracks:
        raise SmokeError(f"search returned no tracks for query {query!r}")
    for track in tracks:
        if not track.id.startswith("zvuk:") or not track.title:
            raise SmokeError("search returned a malformed track")
    state.tracks = tracks
    return f"tracks={len(tracks)}"


async def check_search_page(
    provider: ZvukProvider, state: SmokeState, query: str
) -> str:
    page = await provider.search_page(
        query,
        song_count=4,
        song_offset=0,
        artist_count=2,
        artist_offset=0,
        album_count=2,
        album_offset=0,
    )
    if len(page.tracks) > 4 or len(page.artists) > 2 or len(page.albums) > 2:
        raise SmokeError("search_page exceeded requested counts")
    if not (page.tracks or page.artists or page.albums):
        raise SmokeError("search_page returned no results")
    if page.artists:
        state.artists = page.artists
    if page.albums:
        state.albums = page.albums
    if not state.tracks and page.tracks:
        state.tracks = page.tracks
    offset_page = await provider.search_page(
        query,
        song_count=2,
        song_offset=2,
        artist_count=0,
        album_count=0,
    )
    if len(offset_page.tracks) > 2:
        raise SmokeError("search_page offset exceeded requested count")
    if len(page.tracks) > 2:
        expected = [track.id for track in page.tracks[2:4]]
        actual = [track.id for track in offset_page.tracks]
        if actual != expected:
            raise SmokeError(
                "search_page offset window mismatch "
                f"(expected {len(expected)} tracks, got {len(actual)})"
            )
    return (
        f"tracks={len(page.tracks)} artists={len(page.artists)} "
        f"albums={len(page.albums)} offset_tracks={len(offset_page.tracks)}"
    )


async def check_get_track(provider: ZvukProvider, state: SmokeState) -> str:
    if not state.tracks:
        raise SmokeError("no search tracks available")
    source = state.tracks[0]
    track = await provider.get_track(source.id)
    if track is None:
        raise SmokeError("get_track returned None")
    if track.id != source.id:
        raise SmokeError("get_track returned a different track id")
    if not track.title:
        raise SmokeError("get_track returned an empty title")
    state.track = track
    return "track_resolved"


async def check_get_album(provider: ZvukProvider, state: SmokeState) -> str:
    album_id: str | None = None
    if state.albums:
        album_id = state.albums[0].id
    if album_id is None and state.track is not None:
        album_id = state.track.album_id
    if not album_id:
        raise SmokeError("no album id available from search or track")
    album = await provider.get_album(album_id)
    if album is None:
        raise SmokeError("get_album returned None")
    if album.id != album_id:
        raise SmokeError("get_album returned a different album id")
    state.album = album
    return f"album_tracks={album.track_count}"


async def check_get_artist(provider: ZvukProvider, state: SmokeState) -> str:
    artist_id: str | None = None
    if state.artists:
        artist_id = state.artists[0].id
    if artist_id is None and state.track is not None:
        artist_id = state.track.artist_id
    if artist_id is None and state.album is not None:
        artist_id = state.album.artist_id
    if not artist_id:
        raise SmokeError("no artist id available from search, track or album")
    artist = await provider.get_artist(artist_id)
    if artist is None:
        raise SmokeError("get_artist returned None")
    if artist.id != artist_id:
        raise SmokeError("get_artist returned a different artist id")
    if not artist.name:
        raise SmokeError("get_artist returned an empty name")
    return f"albums={artist.album_count}"


async def check_open_stream(provider: ZvukProvider, state: SmokeState) -> str:
    candidates = [track for track in state.tracks if track.id][:_SAMPLE_TRACKS]
    if not candidates:
        raise SmokeError("no search tracks available")
    last_error: Exception | None = None
    for track in candidates:
        try:
            handle = await provider.open_stream(track.id, quality=Quality.HIGH)
        except ZvukUnavailableError as exc:
            if _is_fatal(exc):
                raise
            last_error = exc
            continue
        try:
            chunk = await anext(handle)
        finally:
            await handle.close()
        if not handle.content_type:
            raise SmokeError("stream handle has no content type")
        if not chunk:
            raise SmokeError("stream returned an empty first chunk")
        return f"content_type={handle.content_type} first_chunk_bytes={len(chunk)}"
    if last_error is None:
        raise SmokeError("open_stream failed for all sampled tracks")
    raise SmokeError(
        f"open_stream failed for all sampled tracks: {type(last_error).__name__}"
    )


async def check_cover(provider: ZvukProvider, state: SmokeState) -> str:
    cover_ids: list[str] = []
    samples: list[Track | Album | None] = [
        *state.tracks[:_SAMPLE_TRACKS],
        state.track,
        state.album,
    ]
    for sample in samples:
        if sample is None:
            continue
        cover_url = sample.cover_url
        if cover_url and cover_url not in cover_ids:
            cover_ids.append(cover_url)
    if not cover_ids:
        raise SmokeError("no cover reference available from sampled objects")
    for cover_id in cover_ids[:_SAMPLE_TRACKS]:
        data = await provider.get_cover(cover_id)
        if data:
            return f"bytes={len(data)}"
    raise SmokeError("get_cover returned no bytes for sampled references")


async def check_lyrics(provider: ZvukProvider, state: SmokeState) -> str:
    candidates = [track for track in state.tracks if track.id][:_SAMPLE_TRACKS]
    if not candidates:
        raise SmokeError("no search tracks available")
    for track in candidates:
        lyrics = await provider.get_lyrics(track.id)
        if lyrics is not None and lyrics.lines:
            return f"synced={lyrics.synced} lines={len(lyrics.lines)}"
    return f"no lyrics for {len(candidates)} sampled tracks"


async def check_playlists(provider: ZvukProvider, state: SmokeState) -> str:
    playlists = await provider.get_playlists()
    if not playlists:
        raise SmokeError("get_playlists returned no playlists")
    state.playlists = playlists
    with_tracks = [playlist for playlist in playlists if playlist.song_count > 0]
    target = (
        min(with_tracks, key=lambda playlist: playlist.song_count)
        if with_tracks
        else playlists[0]
    )
    playlist = await provider.get_playlist(target.id)
    if playlist is None:
        raise SmokeError("get_playlist returned None")
    if playlist.id != target.id:
        raise SmokeError("get_playlist returned a different playlist id")
    return f"listed={len(playlists)} read_entries={len(playlist.entries)}"


async def check_all_artists(provider: ZvukProvider) -> str:
    artists = await provider.get_all_artists()
    if artists:
        first = artists[0]
        if not first.id.startswith("zvuk:") or not first.name:
            raise SmokeError("get_all_artists returned a malformed first artist")
    return f"artists={len(artists)}"


async def check_starred(provider: ZvukProvider, state: SmokeState) -> str:
    starred = await provider.get_starred()
    if any(not track.id.startswith("zvuk:") for track in starred):
        raise SmokeError("get_starred returned a malformed track")
    state.starred = starred
    return f"liked={len(starred)}"


async def check_live_writes(provider: ZvukProvider, state: SmokeState) -> str:
    if state.starred is None:
        raise SmokeError("get_starred baseline unavailable")
    if not state.tracks:
        raise SmokeError("no search tracks available for the write check")
    baseline = {track.id for track in state.starred}
    candidate = next(
        (track for track in state.tracks if track.id not in baseline), None
    )
    if candidate is None:
        raise SmokeError("all sampled tracks are already liked; no unliked candidate")
    try:
        await provider.star(candidate.id)
        after_star = {track.id for track in await provider.get_starred()}
        if candidate.id not in after_star:
            raise SmokeError("starred track did not appear in get_starred")
    finally:
        await provider.unstar(candidate.id)
    after = {track.id for track in await provider.get_starred()}
    if candidate.id in after:
        raise SmokeError("unstar did not remove the liked track")
    if after != baseline:
        raise SmokeError(f"starred baseline changed ({len(baseline)} -> {len(after)})")
    return f"starred_and_restored baseline_liked={len(baseline)}"


async def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--query",
        default=_DEFAULT_QUERY,
        help=f"search query used by smoke checks (default: {_DEFAULT_QUERY})",
    )
    parser.add_argument(
        "--writes",
        action="store_true",
        help="run the star/read-back/unstar check on an unliked track",
    )
    args = parser.parse_args(argv)
    query = str(args.query)
    writes_flag = bool(args.writes)
    writes_env = os.environ.get(ENV_WRITES, "").strip().lower()
    writes_enabled = writes_flag or writes_env in {"1", "true", "yes", "on"}

    token = os.environ.get(ENV_TOKEN, "").strip()
    if not token:
        print(f"FAIL token: {ENV_TOKEN} is not set", flush=True)
        return 1
    try:
        provider = ZvukProvider({"token": token})
    except Exception as exc:
        print(
            f"FAIL provider_init: {describe_exception(exc, token)}",
            flush=True,
        )
        return 1

    state = SmokeState()
    runner = SmokeRunner(token=token, pacer=Pacer(_PACING_SECONDS))
    steps: list[tuple[str, Callable[[], Awaitable[str]]]] = [
        (
            "plugin_capabilities",
            lambda: check_plugin_capabilities(provider),
        ),
        ("search", lambda: check_search(provider, state, query)),
        ("search_page", lambda: check_search_page(provider, state, query)),
        ("get_track", lambda: check_get_track(provider, state)),
        ("get_album", lambda: check_get_album(provider, state)),
        ("get_artist", lambda: check_get_artist(provider, state)),
        ("open_stream", lambda: check_open_stream(provider, state)),
        ("cover", lambda: check_cover(provider, state)),
        ("lyrics", lambda: check_lyrics(provider, state)),
        ("playlists", lambda: check_playlists(provider, state)),
        ("get_all_artists", lambda: check_all_artists(provider)),
        ("get_starred", lambda: check_starred(provider, state)),
    ]
    try:
        for name, func in steps:
            if runner.aborted:
                break
            await runner.step(name, func)
        if not runner.aborted:
            if writes_enabled:
                await runner.step(
                    "live_writes",
                    lambda: check_live_writes(provider, state),
                )
            else:
                print(
                    "SKIP live_writes: read-only run "
                    f"(enable with --writes or {ENV_WRITES}=1)",
                    flush=True,
                )
    finally:
        try:
            await provider.close()
        except Exception as exc:
            runner.failed += 1
            print(
                f"FAIL provider_close: {describe_exception(exc, token)}",
                flush=True,
            )
    print(
        f"SUMMARY passed={runner.passed} failed={runner.failed} "
        f"writes={'enabled' if writes_enabled else 'disabled'} "
        f"aborted={'true' if runner.aborted else 'false'}",
        flush=True,
    )
    return 0 if runner.failed == 0 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(run()))
