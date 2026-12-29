"""Zvuk (SberZvuk) music provider for subshim."""

from __future__ import annotations

import re
from typing import Any, ClassVar
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

import httpx
from subshim.core.models import (
    Album,
    Artist,
    Lyrics,
    LyricsLine,
    Playlist,
    Quality,
    StreamHandle,
    Track,
)
from subshim.core.provider import MusicProvider, ProviderFeature, SearchResult

from .api import (
    ZvukAPI,
    ZvukAPIError,
    ZvukNotFoundError,
    ZvukUnavailableError,
    resolve_quality,
    resolve_token,
)

__all__ = ["ZvukProvider"]

_PLAYLIST_PAGE_SIZE = 50
_PLAYLIST_MAX_PAGES = 200
_COVER_SIZE = "1000x1000"

_LRC_TAG_RE = re.compile(r"\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?\]")
_LRC_LINE_RE = re.compile(r"^((?:\[\d{1,3}:\d{2}(?:[.:]\d{1,3})?\])+)(.*)$")


class ZvukProvider(MusicProvider):
    """MusicProvider backed by the Zvuk (SberZvuk) API."""

    id: ClassVar[str] = "zvuk"
    name: ClassVar[str] = "Zvuk"
    capabilities: ClassVar[frozenset[ProviderFeature]] = frozenset(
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
        }
    )

    def __init__(
        self,
        config: dict[str, Any],
        *,
        client: Any | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        quality = resolve_quality(config)
        self._api = ZvukAPI(
            resolve_token(config),
            quality=quality,
            client=client,
            http_client=http_client,
        )
        self._configured_quality = quality

    # --- helpers ---------------------------------------------------------

    def _strip_id(self, value: str) -> str:
        raw = value.strip()
        prefix = f"{self.id}:"
        while raw.startswith(prefix):
            raw = raw[len(prefix) :].strip()
        return raw

    @staticmethod
    def _text(value: Any) -> str:
        return value if isinstance(value, str) else ""

    @staticmethod
    def _image_src(raw: Any) -> str | None:
        if raw is None:
            return None
        image = getattr(raw, "image", None)
        if image is None:
            return None
        src = getattr(image, "src", None)
        if isinstance(src, str) and src.strip():
            return src
        return None

    def _cover_ref(self, src: str | None) -> str | None:
        if not src:
            return None
        return f"{self.id}:cover:{src}"

    def _artists_str(self, raw_artists: Any, fallback: Any = None) -> str:
        names: list[str] = []
        if isinstance(raw_artists, (list, tuple)):
            for item in raw_artists:
                title = getattr(item, "title", None)
                if isinstance(title, str) and title:
                    names.append(title)
        if not names and isinstance(fallback, (list, tuple)):
            names = [v for v in fallback if isinstance(v, str) and v]
        return ", ".join(names)

    def _first_artist_id(self, raw_artists: Any) -> str | None:
        if isinstance(raw_artists, (list, tuple)) and raw_artists:
            first = getattr(raw_artists[0], "id", None)
            if first is not None and str(first):
                return f"{self.id}:{first}"
        return None

    @staticmethod
    def _year(raw: Any) -> int | None:
        if raw is None:
            return None
        get_year = getattr(raw, "get_year", None)
        if callable(get_year):
            year = get_year()
            if isinstance(year, int) and not isinstance(year, bool):
                return year
        date = getattr(raw, "date", None)
        if isinstance(date, str) and len(date) >= 4 and date[:4].isdigit():
            return int(date[:4])
        return None

    @staticmethod
    def _first_genre(raw: Any) -> str | None:
        if raw is None:
            return None
        genres = getattr(raw, "genres", None)
        if isinstance(genres, (list, tuple)):
            for genre in genres:
                name = getattr(genre, "name", None)
                if isinstance(name, str) and name:
                    return name
        return None

    @staticmethod
    def _int_or_none(value: Any) -> int | None:
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        return None

    def _to_track(
        self,
        raw: Any,
        *,
        release: Any | None = None,
        track_number: int | None = None,
    ) -> Track:
        raw_release = release if release is not None else getattr(raw, "release", None)
        raw_artists = getattr(raw, "artists", None)
        artist = self._artists_str(raw_artists, getattr(raw, "artist_names", None))
        if not artist:
            artist = "Unknown Artist"
        album_title = (
            self._text(getattr(raw_release, "title", None))
            if raw_release is not None
            else ""
        )
        release_id = (
            getattr(raw_release, "id", None) if raw_release is not None else None
        )
        cover_src = self._image_src(raw_release) or self._image_src(raw)
        explicit_raw = getattr(raw, "explicit", None)
        explicit = explicit_raw if isinstance(explicit_raw, bool) else None
        position = (
            track_number if track_number is not None else getattr(raw, "position", None)
        )
        return Track(
            id=f"{self.id}:{raw.id}",
            provider=self.id,
            title=self._text(getattr(raw, "title", None)),
            artist=artist,
            album=album_title or None,
            album_artist=artist or None,
            duration_seconds=self._int_or_none(getattr(raw, "duration", None)),
            track_number=self._int_or_none(position),
            year=self._year(raw_release),
            genre=self._first_genre(raw) or self._first_genre(raw_release),
            explicit=explicit,
            cover_url=self._cover_ref(cover_src),
            artist_id=self._first_artist_id(raw_artists),
            album_id=(
                f"{self.id}:{release_id}"
                if release_id is not None and str(release_id)
                else None
            ),
        )

    def _to_album(self, raw: Any) -> Album:
        raw_artists = getattr(raw, "artists", None)
        raw_tracks = getattr(raw, "tracks", None)
        tracks: list[Track] = []
        if isinstance(raw_tracks, (list, tuple)):
            for index, raw_track in enumerate(raw_tracks, start=1):
                if raw_track is None:
                    continue
                raw_position = self._int_or_none(getattr(raw_track, "position", None))
                number = raw_position if raw_position is not None else index
                tracks.append(
                    self._to_track(raw_track, release=raw, track_number=number)
                )
        duration = sum(track.duration_seconds or 0 for track in tracks)
        artist = self._artists_str(raw_artists)
        return Album(
            id=f"{self.id}:{raw.id}",
            provider=self.id,
            title=self._text(getattr(raw, "title", None)),
            artist=artist or None,
            artist_id=self._first_artist_id(raw_artists),
            year=self._year(raw),
            genre=self._first_genre(raw),
            cover_url=self._cover_ref(self._image_src(raw)),
            track_count=len(tracks),
            duration_seconds=duration,
            tracks=tracks,
        )

    def _to_artist(
        self, raw: Any, *, releases_map: dict[str, Any] | None = None
    ) -> Artist:
        releases_raw = getattr(raw, "releases", None)
        albums: list[Album] = []
        seen: set[str] = set()
        if isinstance(releases_raw, (list, tuple)):
            for release_raw in releases_raw:
                if release_raw is None:
                    continue
                release_id = getattr(release_raw, "id", None)
                key = str(release_id) if release_id is not None else ""
                if key and key in seen:
                    continue
                if key:
                    seen.add(key)
                full = (
                    releases_map.get(key, release_raw)
                    if releases_map is not None and key
                    else release_raw
                )
                albums.append(self._to_album(full))
        popular = getattr(raw, "popular_tracks", None)
        if isinstance(popular, (list, tuple)) and popular:
            track_count = len(popular)
        else:
            track_count = sum(album.track_count for album in albums)
        cover_url = self._cover_ref(self._image_src(raw))
        return Artist(
            id=f"{self.id}:{raw.id}",
            provider=self.id,
            name=self._text(getattr(raw, "title", None)),
            cover_url=cover_url,
            artist_image_url=cover_url,
            album_count=len(albums),
            track_count=track_count,
            albums=albums,
        )

    def _to_playlist(self, raw: Any, *, entries: list[Track]) -> Playlist:
        raw_tracks = getattr(raw, "tracks", None)
        raw_track_count = (
            len(raw_tracks) if isinstance(raw_tracks, (list, tuple)) else 0
        )
        song_count = raw_track_count or len(entries)
        duration = self._int_or_none(getattr(raw, "duration", None))
        if duration is None:
            duration = sum(track.duration_seconds or 0 for track in entries)
        user_id = getattr(raw, "user_id", None)
        description = getattr(raw, "description", None)
        updated = getattr(raw, "updated", None)
        return Playlist(
            id=f"{self.id}:{raw.id}",
            provider=self.id,
            name=self._text(getattr(raw, "title", None)),
            comment=(description if isinstance(description, str) else None),
            owner=str(user_id) if user_id is not None else "",
            public=bool(getattr(raw, "is_public", False)),
            song_count=song_count,
            duration_seconds=duration,
            changed=updated if isinstance(updated, str) else None,
            cover_url=self._cover_ref(self._image_src(raw)),
            entries=entries,
        )

    def _cover_url(self, src: str) -> str | None:
        candidate = src.strip()
        if candidate.startswith("//"):
            candidate = f"https:{candidate}"
        elif candidate.startswith("/"):
            candidate = f"https://zvuk.com{candidate}"
        parsed = urlparse(candidate)
        if parsed.scheme not in ("http", "https"):
            return None
        host = (parsed.hostname or "").lower()
        if host != "zvuk.com" and not host.endswith(".zvuk.com"):
            return None
        query = parse_qs(parsed.query, keep_blank_values=True)
        query["size"] = [_COVER_SIZE]
        new_query = urlencode(query, doseq=True)
        return urlunparse(parsed._replace(query=new_query))

    async def _search_block(
        self,
        query: str,
        *,
        limit: int,
        tracks: bool,
        artists: bool,
        releases: bool,
    ) -> Any | None:
        try:
            return await self._api.search(
                query,
                limit=limit,
                tracks=tracks,
                artists=artists,
                releases=releases,
            )
        except ZvukNotFoundError:
            return None

    @staticmethod
    def _items(block: Any) -> list[Any]:
        items = getattr(block, "items", None)
        if not isinstance(items, (list, tuple)):
            return []
        return [item for item in items if item is not None]

    # --- search ----------------------------------------------------------

    async def search(self, query: str, *, limit: int = 20) -> list[Track]:
        if limit <= 0:
            return []
        result = await self._search_block(
            query,
            limit=limit,
            tracks=True,
            artists=False,
            releases=False,
        )
        block = getattr(result, "tracks", None) if result is not None else None
        return [self._to_track(raw) for raw in self._items(block)[:limit]]

    async def search_all(
        self,
        query: str,
        *,
        limit: int = 20,
        artist_count: int = 10,
        album_count: int = 10,
    ) -> SearchResult:
        track_limit = max(limit, 0)
        artists_limit = max(artist_count, 0)
        albums_limit = max(album_count, 0)
        if track_limit == 0 and artists_limit == 0 and albums_limit == 0:
            return SearchResult()
        api_limit = max(track_limit, artists_limit, albums_limit, 1)
        result = await self._search_block(
            query,
            limit=api_limit,
            tracks=track_limit > 0,
            artists=artists_limit > 0,
            releases=albums_limit > 0,
        )
        tracks: list[Track] = []
        artists: list[Artist] = []
        albums: list[Album] = []
        if result is not None:
            if track_limit > 0:
                tracks = [
                    self._to_track(raw)
                    for raw in self._items(getattr(result, "tracks", None))[
                        :track_limit
                    ]
                ]
            if artists_limit > 0:
                artists = [
                    self._to_artist(raw)
                    for raw in self._items(getattr(result, "artists", None))[
                        :artists_limit
                    ]
                ]
            if albums_limit > 0:
                albums = [
                    self._to_album(raw)
                    for raw in self._items(getattr(result, "releases", None))[
                        :albums_limit
                    ]
                ]
        return SearchResult(tracks=tracks, artists=artists, albums=albums)

    async def search_page(
        self,
        query: str,
        *,
        song_count: int = 20,
        song_offset: int = 0,
        artist_count: int = 10,
        artist_offset: int = 0,
        album_count: int = 10,
        album_offset: int = 0,
    ) -> SearchResult:
        """Return independently offset slices of search results.

        ``zvuk-music`` 0.6.6 exposes a per-type ``limit`` but its cursor
        variable names for artists/releases do not match the GraphQL query
        (``artistCursor``/``releaseCursor`` instead of
        ``artistsCursor``/``releasesCursor``). The provider therefore asks
        for ``offset + count`` items per type and slices locally, which keeps
        each type's offset independent (ADR-0026).
        """
        tracks: list[Track] = []
        artists: list[Artist] = []
        albums: list[Album] = []

        if song_count > 0:
            offset = max(song_offset, 0)
            wanted = offset + song_count
            result = await self._search_block(
                query,
                limit=wanted,
                tracks=True,
                artists=False,
                releases=False,
            )
            block = getattr(result, "tracks", None) if result is not None else None
            selected = self._items(block)[offset:wanted]
            tracks = [self._to_track(raw) for raw in selected]

        if artist_count > 0:
            offset = max(artist_offset, 0)
            wanted = offset + artist_count
            result = await self._search_block(
                query,
                limit=wanted,
                tracks=False,
                artists=True,
                releases=False,
            )
            block = getattr(result, "artists", None) if result is not None else None
            selected = self._items(block)[offset:wanted]
            artists = [self._to_artist(raw) for raw in selected]

        if album_count > 0:
            offset = max(album_offset, 0)
            wanted = offset + album_count
            result = await self._search_block(
                query,
                limit=wanted,
                tracks=False,
                artists=False,
                releases=True,
            )
            block = getattr(result, "releases", None) if result is not None else None
            selected = self._items(block)[offset:wanted]
            albums = [self._to_album(raw) for raw in selected]

        return SearchResult(tracks=tracks, artists=artists, albums=albums)

    # --- catalog ---------------------------------------------------------

    async def get_track(self, track_id: str) -> Track | None:
        raw_id = self._strip_id(track_id)
        if not raw_id:
            return None
        try:
            raw = await self._api.get_track(raw_id)
        except ZvukNotFoundError:
            return None
        if raw is None:
            return None
        return self._to_track(raw)

    async def get_album(self, album_id: str) -> Album | None:
        raw_id = self._strip_id(album_id)
        if not raw_id:
            return None
        try:
            raw = await self._api.get_album(raw_id)
        except ZvukNotFoundError:
            return None
        if raw is None:
            return None
        return self._to_album(raw)

    async def get_artist(self, artist_id: str) -> Artist | None:
        raw_id = self._strip_id(artist_id)
        if not raw_id:
            return None
        try:
            raw_artists = await self._api.get_artists([raw_id], with_releases=True)
        except ZvukNotFoundError:
            return None
        artists = (
            [item for item in (raw_artists or []) if item is not None]
            if isinstance(raw_artists, (list, tuple))
            else []
        )
        if not artists:
            return None
        raw = artists[0]
        releases_raw = getattr(raw, "releases", None)
        release_ids: list[str] = []
        if isinstance(releases_raw, (list, tuple)):
            for release in releases_raw:
                rid = getattr(release, "id", None)
                if rid is not None and str(rid):
                    release_ids.append(str(rid))
        full_map: dict[str, Any] = {}
        if release_ids:
            try:
                full_releases = await self._api.get_releases(release_ids)
            except ZvukNotFoundError:
                full_releases = []
            if isinstance(full_releases, (list, tuple)):
                for release in full_releases:
                    if release is None:
                        continue
                    rid = getattr(release, "id", None)
                    if rid is not None and str(rid):
                        full_map[str(rid)] = release
        return self._to_artist(raw, releases_map=full_map)

    # --- streaming -------------------------------------------------------

    def _select_stream(self, stream: Any, desired: Quality) -> tuple[str, str] | None:
        """Pick a direct stream URL without ever touching ``flacdrm``."""
        candidates: tuple[tuple[str, str], ...]
        if desired == Quality.LOSSLESS:
            candidates = (
                ("flac", "audio/mp4"),
                ("high", "audio/mpeg"),
                ("mid", "audio/mpeg"),
            )
        elif desired == Quality.HIGH:
            candidates = (
                ("high", "audio/mpeg"),
                ("mid", "audio/mpeg"),
            )
        else:
            candidates = (("mid", "audio/mpeg"),)
        for attribute, content_type in candidates:
            value = getattr(stream, attribute, None)
            if isinstance(value, str) and value:
                return value, content_type
        return None

    async def open_stream(
        self, track_id: str, *, quality: Quality | None = None
    ) -> StreamHandle:
        raw_id = self._strip_id(track_id)
        if not raw_id:
            raise ValueError("Empty Zvuk track id")
        try:
            streams = await self._api.get_stream_urls(raw_id)
        except ZvukNotFoundError as exc:
            raise ZvukUnavailableError(
                "No playable Zvuk stream available for this track"
            ) from exc
        stream = None
        if isinstance(streams, (list, tuple)):
            stream = next((item for item in streams if item is not None), None)
        if stream is None:
            raise ZvukUnavailableError(
                "No playable Zvuk stream available for this track"
            )
        desired = quality if quality is not None else self._configured_quality
        choice = self._select_stream(stream, desired)
        if choice is None:
            raise ZvukUnavailableError(
                "No playable Zvuk stream available for this track"
            )
        url, content_type = choice
        return await self._api.open_stream(url, content_type=content_type)

    # --- artwork / lyrics ------------------------------------------------

    async def get_cover(self, cover_id: str) -> bytes | None:
        raw_id = cover_id.strip()
        while True:
            if raw_id.startswith(f"{self.id}:"):
                raw_id = raw_id[len(self.id) + 1 :].strip()
            elif raw_id.startswith("cover:"):
                raw_id = raw_id[len("cover:") :].strip()
            else:
                break
        if not raw_id:
            return None
        url = self._cover_url(raw_id)
        if url is None:
            return None
        return await self._api.fetch_cover(url)

    async def get_lyrics(self, track_id: str) -> Lyrics | None:
        raw_id = self._strip_id(track_id)
        if not raw_id:
            return None
        try:
            raw = await self._api.get_lyrics(raw_id)
        except ZvukAPIError:
            return None
        if raw is None:
            return None
        text = getattr(raw, "lyrics", None)
        if not isinstance(text, str) or not text.strip():
            return None
        if bool(getattr(raw, "is_synced", False)):
            lines = self._parse_lrc(text)
            if lines:
                return Lyrics(synced=True, lines=lines)
        return Lyrics(
            synced=False,
            lines=[LyricsLine(text=text.strip())],
        )

    @staticmethod
    def _parse_lrc(text: str) -> list[LyricsLine]:
        lines: list[LyricsLine] = []
        for raw_line in text.splitlines():
            match = _LRC_LINE_RE.match(raw_line.strip())
            if match is None:
                continue
            lyric = match.group(2).strip()
            if not lyric:
                continue
            for minutes, seconds, fraction in _LRC_TAG_RE.findall(match.group(1)):
                frac_ms = int(fraction.ljust(3, "0")[:3]) if fraction else 0
                start_ms = (int(minutes) * 60 + int(seconds)) * 1000 + frac_ms
                lines.append(LyricsLine(text=lyric, start=start_ms))
        return lines

    # --- playlists -------------------------------------------------------

    async def get_playlists(self) -> list[Playlist]:
        try:
            items = await self._api.get_user_playlists()
        except ZvukNotFoundError:
            return []
        ids: list[str] = []
        seen: set[str] = set()
        if isinstance(items, (list, tuple)):
            for item in items:
                item_id = getattr(item, "id", None)
                if item_id is None:
                    continue
                key = str(item_id)
                if key and key not in seen:
                    seen.add(key)
                    ids.append(key)
        if not ids:
            return []
        try:
            raw_playlists = await self._api.get_playlists(ids)
        except ZvukNotFoundError:
            return []
        if not isinstance(raw_playlists, (list, tuple)):
            return []
        return [
            self._to_playlist(raw, entries=[])
            for raw in raw_playlists
            if raw is not None
        ]

    async def _playlist_tracks(self, raw_id: str) -> list[Any]:
        tracks: list[Any] = []
        offset = 0
        for _ in range(_PLAYLIST_MAX_PAGES):
            try:
                page = await self._api.get_playlist_tracks(
                    raw_id, limit=_PLAYLIST_PAGE_SIZE, offset=offset
                )
            except ZvukNotFoundError:
                break
            if not isinstance(page, (list, tuple)):
                break
            page_items = [item for item in page if item is not None]
            if not page_items:
                break
            tracks.extend(page_items)
            if len(page_items) < _PLAYLIST_PAGE_SIZE:
                break
            offset += len(page_items)
        return tracks

    async def get_playlist(self, playlist_id: str) -> Playlist | None:
        raw_id = self._strip_id(playlist_id)
        if not raw_id:
            return None
        try:
            raw = await self._api.get_playlist(raw_id)
        except ZvukNotFoundError:
            return None
        if raw is None:
            return None
        raw_tracks = await self._playlist_tracks(raw_id)
        entries = [self._to_track(item) for item in raw_tracks]
        return self._to_playlist(raw, entries=entries)

    # --- library / starred ----------------------------------------------

    async def get_all_artists(self) -> list[Artist]:
        try:
            collection = await self._api.get_collection()
        except ZvukNotFoundError:
            return []
        if collection is None:
            return []
        artist_items = getattr(collection, "artists", None)
        artist_ids: list[str] = []
        seen_ids: set[str] = set()
        if isinstance(artist_items, (list, tuple)):
            for item in artist_items:
                item_id = getattr(item, "id", None)
                if item_id is None:
                    continue
                key = str(item_id)
                if key and key not in seen_ids:
                    seen_ids.add(key)
                    artist_ids.append(key)
        if not artist_ids:
            return []
        try:
            raw_artists = await self._api.get_artists(artist_ids, with_releases=True)
        except ZvukNotFoundError:
            raw_artists = []
        if not isinstance(raw_artists, (list, tuple)):
            return []
        artists_raw = [a for a in raw_artists if a is not None]
        release_ids: list[str] = []
        seen_releases: set[str] = set()
        for artist_raw in artists_raw:
            releases_raw = getattr(artist_raw, "releases", None)
            if not isinstance(releases_raw, (list, tuple)):
                continue
            for release in releases_raw:
                rid = getattr(release, "id", None)
                if rid is None:
                    continue
                key = str(rid)
                if key and key not in seen_releases:
                    seen_releases.add(key)
                    release_ids.append(key)
        full_map: dict[str, Any] = {}
        if release_ids:
            try:
                full_releases = await self._api.get_releases(release_ids)
            except ZvukNotFoundError:
                full_releases = []
            if isinstance(full_releases, (list, tuple)):
                for release in full_releases:
                    if release is None:
                        continue
                    rid = getattr(release, "id", None)
                    if rid is not None and str(rid):
                        full_map[str(rid)] = release
        return [
            self._to_artist(artist_raw, releases_map=full_map)
            for artist_raw in artists_raw
        ]

    async def get_starred(self) -> list[Track]:
        try:
            liked = await self._api.get_liked_tracks()
        except ZvukNotFoundError:
            return []
        if not isinstance(liked, (list, tuple)):
            return []
        raw_ids: list[str] = []
        seen: set[str] = set()
        for item in liked:
            item_id = getattr(item, "id", None)
            if item_id is None:
                continue
            key = str(item_id)
            if key and key not in seen:
                seen.add(key)
                raw_ids.append(key)
        if not raw_ids:
            return []
        try:
            full_tracks = await self._api.get_tracks(raw_ids)
        except ZvukNotFoundError:
            return []
        if not isinstance(full_tracks, (list, tuple)):
            return []
        by_id: dict[str, Any] = {}
        for track in full_tracks:
            if track is None:
                continue
            tid = getattr(track, "id", None)
            if tid is not None and str(tid):
                by_id[str(tid)] = track
        return [self._to_track(by_id[raw_id]) for raw_id in raw_ids if raw_id in by_id]

    async def star(self, track_id: str) -> None:
        raw_id = self._strip_id(track_id)
        if not raw_id:
            return
        ok = await self._api.like_track(raw_id)
        if not ok:
            raise ZvukAPIError("Zvuk did not confirm adding the track to liked")

    async def unstar(self, track_id: str) -> None:
        raw_id = self._strip_id(track_id)
        if not raw_id:
            return
        ok = await self._api.unlike_track(raw_id)
        if not ok:
            raise ZvukAPIError("Zvuk did not confirm removing the track from liked")

    async def close(self) -> None:
        await self._api.close()
