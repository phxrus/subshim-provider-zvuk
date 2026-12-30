"""Zvuk (SberZvuk) music provider for subshim."""

from __future__ import annotations

import random
import re
import time
from types import SimpleNamespace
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
from subshim.providers.subsonic.api import SubsonicError

from .api import (
    SearchKind,
    ZVUK_SEARCH_MAX_LIMIT,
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
_SEARCH_PAGE_SIZE = ZVUK_SEARCH_MAX_LIMIT
_SEARCH_MAX_PAGES = 50
_RELEASE_MEMO_TTL_SECONDS = 900.0
_RELEASE_MEMO_MAX_ENTRIES = 256
_ARTIST_RELEASES_PAGE_SIZE = 100
_ARTIST_RELEASES_MAX_PAGES = 50
_LIBRARY_ARTIST_BATCH = 20
_LIBRARY_RELEASE_BATCH = 50
_LIBRARY_TRACK_BATCH = 50
_EDITORIAL_ALBUM_LIMIT = 120
_EDITORIAL_PLAYLIST_TRACK_LIMIT = 50
_EDITORIAL_RELEASE_BATCH = 50
_EDITORIAL_ALBUM_MEMO_KEY = "editorial:albums"
_SIMILAR_ARTIST_SEARCH_LIMIT = 10
_SIMILAR_SYNTHESIS_TRACK_LIMIT = 50

_LRC_TAG_RE = re.compile(r"\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?\]")
_LRC_LINE_RE = re.compile(r"^((?:\[\d{1,3}:\d{2}(?:[.:]\d{1,3})?\])+)(.*)$")


def _field(obj: Any, name: str, default: Any = None) -> Any:
    """Read a field from either a model object or a plain dict payload."""
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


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
            ProviderFeature.SIMILAR_SONGS,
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
        self._memo: dict[str, tuple[float, Any]] = {}

    # --- helpers ---------------------------------------------------------

    def _strip_id(self, value: str) -> str:
        raw = value.strip()
        prefix = f"{self.id}:"
        while raw.startswith(prefix):
            raw = raw[len(prefix) :].strip()
        return raw

    def _raw_song_id(self, value: str) -> str:
        raw = self._strip_id(value)
        for prefix in ("song:", "track:"):
            if raw.startswith(prefix):
                return raw[len(prefix) :].strip()
        return raw

    def _raw_playlist_id(self, value: str) -> str:
        raw = self._strip_id(value)
        if raw.startswith("playlist:"):
            return raw[len("playlist:") :].strip()
        return raw

    @staticmethod
    def _text(value: Any) -> str:
        return value if isinstance(value, str) else ""

    @staticmethod
    def _image_src(raw: Any) -> str | None:
        if raw is None:
            return None
        image = _field(raw, "image")
        if image is None:
            return None
        src = _field(image, "src")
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
                title = _field(item, "title")
                if isinstance(title, str) and title:
                    names.append(title)
        if not names and isinstance(fallback, (list, tuple)):
            names = [v for v in fallback if isinstance(v, str) and v]
        return ", ".join(names)

    def _first_artist_id(self, raw_artists: Any) -> str | None:
        if isinstance(raw_artists, (list, tuple)) and raw_artists:
            first = _field(raw_artists[0], "id")
            if first is not None and str(first):
                return f"{self.id}:{first}"
        return None

    @staticmethod
    def _year(raw: Any) -> int | None:
        if raw is None:
            return None
        get_year = _field(raw, "get_year")
        if callable(get_year):
            year = get_year()
            if isinstance(year, int) and not isinstance(year, bool):
                return year
        date = _field(raw, "date")
        if isinstance(date, str) and len(date) >= 4 and date[:4].isdigit():
            return int(date[:4])
        return None

    @staticmethod
    def _first_genre(raw: Any) -> str | None:
        if raw is None:
            return None
        genres = _field(raw, "genres")
        if isinstance(genres, (list, tuple)):
            for genre in genres:
                name = _field(genre, "name")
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
        raw_release = release if release is not None else _field(raw, "release")
        raw_artists = _field(raw, "artists")
        artist = self._artists_str(raw_artists, _field(raw, "artist_names"))
        if not artist and raw_release is not None:
            artist = self._artists_str(_field(raw_release, "artists"))
        if not artist:
            artist = "Unknown Artist"
        album_title = (
            self._text(_field(raw_release, "title")) if raw_release is not None else ""
        )
        release_id = _field(raw_release, "id") if raw_release is not None else None
        cover_src = self._image_src(raw_release) or self._image_src(raw)
        explicit_raw = _field(raw, "explicit")
        explicit = explicit_raw if isinstance(explicit_raw, bool) else None
        position = track_number if track_number is not None else _field(raw, "position")
        artist_id = self._first_artist_id(raw_artists) or self._first_artist_id(
            _field(raw_release, "artists")
        )
        return Track(
            id=f"{self.id}:{_field(raw, 'id')}",
            provider=self.id,
            title=self._text(_field(raw, "title")),
            artist=artist,
            album=album_title or None,
            album_artist=artist or None,
            duration_seconds=self._int_or_none(_field(raw, "duration")),
            track_number=self._int_or_none(position),
            year=self._year(raw_release),
            genre=self._first_genre(raw) or self._first_genre(raw_release),
            explicit=explicit,
            cover_url=self._cover_ref(cover_src),
            artist_id=artist_id,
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
        self,
        raw: Any,
        *,
        releases_map: dict[str, Any] | None = None,
        releases: list[Any] | None = None,
    ) -> Artist:
        releases_raw = (
            releases if releases is not None else getattr(raw, "releases", None)
        )
        albums: list[Album] = []
        seen: set[str] = set()
        if isinstance(releases_raw, (list, tuple)):
            for release_raw in releases_raw:
                if release_raw is None:
                    continue
                key = self._normalize_id(release_raw) or ""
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
        limit = max(1, min(limit, ZVUK_SEARCH_MAX_LIMIT))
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

    def _memo_get(self, key: str) -> Any | None:
        entry = self._memo.get(key)
        if entry is None:
            return None
        expires_at, value = entry
        if expires_at <= time.monotonic():
            self._memo.pop(key, None)
            return None
        return value

    def _memo_set(self, key: str, value: Any) -> None:
        self._memo.pop(key, None)
        self._memo[key] = (time.monotonic() + _RELEASE_MEMO_TTL_SECONDS, value)
        while len(self._memo) > _RELEASE_MEMO_MAX_ENTRIES:
            oldest = next(iter(self._memo))
            self._memo.pop(oldest, None)

    async def _memo_release(self, release_id: str) -> Any | None:
        key = f"rel:{release_id}"
        cached = self._memo_get(key)
        if cached is not None:
            return cached
        try:
            release = await self._api.get_album(release_id)
        except ZvukAPIError:
            return None
        if release is None:
            return None
        self._memo_set(key, release)
        return release

    def _release_track_number(self, release: Any, raw_id: str) -> int | None:
        raw_tracks = getattr(release, "tracks", None)
        if not isinstance(raw_tracks, (list, tuple)):
            return None
        target = self._normalize_id(raw_id)
        for index, release_track in enumerate(raw_tracks, start=1):
            if release_track is None:
                continue
            if self._normalize_id(release_track) == target:
                return index
        return None

    @staticmethod
    def _items(block: Any) -> list[Any]:
        items = _field(block, "items")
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

    async def _search_kind_items(
        self,
        query: str,
        *,
        kind: SearchKind,
        offset: int,
        count: int,
    ) -> list[Any]:
        """Return a page of raw results for one search kind.

        Every request uses the server's maximum page size (100) so local pages
        are slices of one deterministic result window. Deeper offsets follow
        ``page.cursor`` and dedupe by id because the upstream rank order can
        shift between cursor pages; ``page.total`` is ignored because it is
        not consistent across query shapes.
        """
        start = max(offset, 0)
        wanted = max(count, 0)
        if wanted == 0:
            return []
        need = start + wanted
        items: list[Any] = []
        seen_ids: set[str] = set()
        seen_cursors: set[str] = set()
        cursor: str | None = None
        for _ in range(_SEARCH_MAX_PAGES):
            try:
                block = await self._api.search_block(
                    query,
                    kind=kind,
                    limit=_SEARCH_PAGE_SIZE,
                    cursor=cursor,
                )
            except ZvukNotFoundError:
                break
            page_items = self._items(block)
            for raw in page_items:
                key = self._normalize_id(raw)
                if key is not None:
                    if key in seen_ids:
                        continue
                    seen_ids.add(key)
                items.append(raw)
            if len(items) >= need:
                break
            page = getattr(block, "page", None) if block is not None else None
            next_cursor = getattr(page, "cursor", None) if page is not None else None
            if (
                not page_items
                or not isinstance(next_cursor, str)
                or not next_cursor
                or next_cursor == cursor
                or next_cursor in seen_cursors
            ):
                break
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        return items[start : start + wanted]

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
        track_limit = max(song_count, 0)
        artists_limit = max(artist_count, 0)
        albums_limit = max(album_count, 0)
        if not query.strip() or (
            track_limit == 0 and artists_limit == 0 and albums_limit == 0
        ):
            return SearchResult()
        tracks = await self._search_kind_items(
            query,
            kind="tracks",
            offset=song_offset,
            count=track_limit,
        )
        artists = await self._search_kind_items(
            query,
            kind="artists",
            offset=artist_offset,
            count=artists_limit,
        )
        releases = await self._search_kind_items(
            query,
            kind="releases",
            offset=album_offset,
            count=albums_limit,
        )
        return SearchResult(
            tracks=[self._to_track(raw) for raw in tracks],
            artists=[self._to_artist(raw) for raw in artists],
            albums=[self._to_album(raw) for raw in releases],
        )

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
        raw_release = getattr(raw, "release", None)
        genre = self._first_genre(raw) or self._first_genre(raw_release)
        position = self._int_or_none(getattr(raw, "position", None))
        if genre is not None and position is not None:
            return self._to_track(raw)
        release_id = self._normalize_id(raw_release)
        if release_id is None:
            return self._to_track(raw)
        full_release = await self._memo_release(release_id)
        if full_release is None:
            return self._to_track(raw)
        track_number = (
            position
            if position is not None
            else self._release_track_number(full_release, raw_id)
        )
        return self._to_track(
            raw,
            release=full_release,
            track_number=track_number,
        )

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

    async def _editorial_albums(self) -> list[Album]:
        cached = self._memo_get(_EDITORIAL_ALBUM_MEMO_KEY)
        if isinstance(cached, list):
            return cached
        try:
            raw_playlist_ids = await self._api.get_editorial_playlist_ids()
        except ZvukAPIError:
            return []
        playlist_ids: list[str] = []
        if isinstance(raw_playlist_ids, (list, tuple)):
            for item in raw_playlist_ids:
                playlist_id = self._normalize_id(item)
                if playlist_id is not None:
                    playlist_ids.append(playlist_id)
        release_ids: list[str] = []
        seen_release_ids: set[str] = set()
        complete = True
        for playlist_id in playlist_ids:
            try:
                raw_tracks = await self._api.get_playlist_tracks(
                    playlist_id,
                    limit=_EDITORIAL_PLAYLIST_TRACK_LIMIT,
                    offset=0,
                )
            except ZvukAPIError:
                complete = False
                continue
            if not isinstance(raw_tracks, (list, tuple)):
                continue
            for track in raw_tracks:
                if len(release_ids) >= _EDITORIAL_ALBUM_LIMIT:
                    break
                if track is None:
                    continue
                release = getattr(track, "release", None)
                if not isinstance(release, dict):
                    continue
                release_id = self._normalize_id(release.get("id"))
                if release_id is None or release_id in seen_release_ids:
                    continue
                seen_release_ids.add(release_id)
                release_ids.append(release_id)
        albums: list[Album] = []
        seen_album_ids: set[str] = set()
        for batch in self._batches(release_ids, _EDITORIAL_RELEASE_BATCH):
            try:
                raw_releases = await self._api.get_releases(batch)
            except ZvukAPIError:
                complete = False
                continue
            for raw_release in self._raw_list(raw_releases):
                album = self._to_album(raw_release)
                if album.id in seen_album_ids:
                    continue
                seen_album_ids.add(album.id)
                albums.append(album)
        if complete:
            self._memo_set(_EDITORIAL_ALBUM_MEMO_KEY, albums)
        return albums

    async def get_album_list(
        self, list_type: str, *, size: int = 10, offset: int = 0
    ) -> list[Album]:
        """List albums from the memoized editorial playlist release pool."""
        albums = await self._editorial_albums()
        if list_type == "random":
            ordered = list(albums)
            random.shuffle(ordered)
        elif list_type in {"newest", "recent", "byYear"}:
            ordered = sorted(
                albums,
                key=lambda album: album.year or 0,
                reverse=True,
            )
        elif list_type == "alphabeticalByName":
            ordered = sorted(albums, key=lambda album: album.title.casefold())
        elif list_type == "alphabeticalByArtist":
            ordered = sorted(
                albums,
                key=lambda album: (album.artist or "").casefold(),
            )
        else:
            return []
        safe_offset = max(offset, 0)
        safe_size = max(size, 0)
        return ordered[safe_offset : safe_offset + safe_size]

    # --- similar songs ---------------------------------------------------

    async def get_similar_songs(self, item_id: str, *, count: int = 50) -> list[Track]:
        """Return radio tracks for an ``artist:``/``album:``/``track:`` id."""
        if count <= 0:
            return []
        raw = self._strip_id(item_id)
        kind, sep, raw_id = raw.partition(":")
        raw_id = raw_id.strip()
        if not sep or not raw_id:
            return []
        if kind == "artist":
            return await self._similar_for_artist(raw_id, count=count)
        if kind == "album":
            return await self._similar_for_album(raw_id, count=count)
        if kind in {"track", "song"}:
            return await self._similar_for_track(raw_id, count=count)
        return []

    async def _similar_for_artist(
        self,
        artist_id: str,
        *,
        count: int,
        exclude_raw: str | None = None,
    ) -> list[Track]:
        first = self._normalize_id(artist_id)
        if first is None:
            return []
        second = await self._second_artist_id(first)
        if second is None:
            return []
        tracks = await self._synthesis_tracks(
            first, second, limit=min(_SIMILAR_SYNTHESIS_TRACK_LIMIT, count)
        )
        return self._merge_tracks([], tracks, exclude_raw=exclude_raw, cap=count)

    async def _similar_for_album(
        self,
        album_id: str,
        *,
        count: int,
        exclude_raw: str | None = None,
    ) -> list[Track]:
        try:
            album = await self.get_album(album_id)
        except ZvukAPIError:
            album = None
        own_tracks = list(album.tracks) if album is not None else []
        merged = self._merge_tracks(own_tracks, [], exclude_raw=exclude_raw, cap=count)
        if album is None or len(merged) >= count:
            return merged
        artist_raw = self._strip_id(album.artist_id) if album.artist_id else ""
        first = self._normalize_id(artist_raw)
        if first is None:
            return merged
        second = await self._second_artist_id(first)
        if second is None:
            return merged
        synthesis = await self._synthesis_tracks(
            first, second, limit=min(_SIMILAR_SYNTHESIS_TRACK_LIMIT, count)
        )
        return self._merge_tracks(merged, synthesis, exclude_raw=exclude_raw, cap=count)

    async def _similar_for_track(self, track_id: str, *, count: int) -> list[Track]:
        seed = self._normalize_id(track_id)
        if seed is None:
            return []
        try:
            track = await self.get_track(seed)
        except ZvukAPIError:
            track = None
        if track is None:
            return []
        album_raw = self._strip_id(track.album_id) if track.album_id else ""
        artist_raw = self._strip_id(track.artist_id) if track.artist_id else ""
        if album_raw:
            result = await self._similar_for_album(
                album_raw, count=count, exclude_raw=seed
            )
            if result:
                return result
        if artist_raw:
            return await self._similar_for_artist(
                artist_raw, count=count, exclude_raw=seed
            )
        return []

    async def _second_artist_id(self, first_artist_id: str) -> str | None:
        first = self._normalize_id(first_artist_id)
        if first is None:
            return None
        key = f"similar-artist:{first}"
        cached = self._memo_get(key)
        if isinstance(cached, str):
            return cached or None
        lookup_failed = False
        related: Any = None
        name = ""
        try:
            raw_artists = await self._api.get_artists(
                [first],
                with_releases=True,
                with_related_artists=True,
            )
        except ZvukAPIError:
            raw_artists = []
            lookup_failed = True
        for raw_artist in self._raw_list(raw_artists):
            if self._normalize_id(_field(raw_artist, "id", raw_artist)) == first:
                related = _field(raw_artist, "related_artists")
                name = self._text(_field(raw_artist, "title"))
                break
        for entry in self._raw_list(related):
            candidate = self._normalize_id(_field(entry, "id", entry))
            if candidate is not None and candidate != first:
                self._memo_set(key, candidate)
                return candidate
        if name:
            try:
                result = await self._search_block(
                    name,
                    limit=_SIMILAR_ARTIST_SEARCH_LIMIT,
                    tracks=False,
                    artists=True,
                    releases=False,
                )
            except ZvukAPIError:
                result = None
                lookup_failed = True
            block = _field(result, "artists") if result is not None else None
            for raw_artist in self._items(block):
                candidate = self._normalize_id(_field(raw_artist, "id", raw_artist))
                if candidate is not None and candidate != first:
                    self._memo_set(key, candidate)
                    return candidate
        if not lookup_failed:
            self._memo_set(key, "")
        return None

    async def _synthesis_tracks(
        self,
        first_artist_id: str,
        second_artist_id: str,
        *,
        limit: int,
    ) -> list[Track]:
        limit = max(1, min(limit, _SIMILAR_SYNTHESIS_TRACK_LIMIT))
        key = f"synthesis:{first_artist_id}:{second_artist_id}"
        cached = self._memo_get(key)
        if isinstance(cached, tuple) and len(cached) == 2:
            cached_limit, cached_tracks = cached
            if (
                isinstance(cached_limit, int)
                and isinstance(cached_tracks, list)
                and cached_limit >= limit
            ):
                return cached_tracks
        try:
            playlist = await self._api.synthesis_playlist_build(
                first_artist_id, second_artist_id
            )
        except ZvukAPIError:
            return []
        playlist_id = self._normalize_id(_field(playlist, "id", playlist))
        if playlist_id is None:
            return []
        fetch_failed = False
        try:
            raw_tracks = await self._api.get_playlist_tracks(
                playlist_id, limit=limit, offset=0
            )
        except ZvukAPIError:
            fetch_failed = True
            raw_tracks = _field(playlist, "tracks")
        tracks = self._playlist_tracks_to_tracks(raw_tracks)
        if not fetch_failed or tracks:
            self._memo_set(key, (limit, tracks))
        return tracks

    def _playlist_tracks_to_tracks(self, raw_tracks: Any) -> list[Track]:
        tracks: list[Track] = []
        for raw in self._raw_list(raw_tracks):
            raw_id = self._normalize_id(_field(raw, "id", raw))
            if raw_id is None:
                continue
            title = self._text(_field(raw, "title"))
            if not title.strip():
                continue
            track = self._to_track(raw)
            if self._is_playable_track(track):
                tracks.append(track)
        return tracks

    def _is_playable_track(self, track: Track) -> bool:
        prefix = f"{self.id}:"
        if not isinstance(track.id, str) or not track.id.startswith(prefix):
            return False
        if not track.id[len(prefix) :].strip():
            return False
        if not track.title.strip() or not track.artist.strip():
            return False
        return True

    def _merge_tracks(
        self,
        primary: list[Track],
        secondary: list[Track],
        *,
        exclude_raw: str | None = None,
        cap: int,
    ) -> list[Track]:
        if cap <= 0:
            return []
        exclude_id = f"{self.id}:{exclude_raw}" if exclude_raw else None
        merged: list[Track] = []
        seen: set[str] = set()
        for track in (*primary, *secondary):
            if not self._is_playable_track(track):
                continue
            if track.id in seen:
                continue
            if exclude_id is not None and track.id == exclude_id:
                continue
            seen.add(track.id)
            merged.append(track)
            if len(merged) >= cap:
                break
        return merged

    @staticmethod
    def _raw_list(value: Any) -> list[Any]:
        if not isinstance(value, (list, tuple)):
            return []
        return [item for item in value if item is not None]

    @staticmethod
    def _batches(values: list[str], size: int) -> list[list[str]]:
        return [values[index : index + size] for index in range(0, len(values), size)]

    def _unique_raws(self, values: Any) -> list[Any]:
        unique: list[Any] = []
        seen: set[str] = set()
        for item in self._raw_list(values):
            key = self._normalize_id(item)
            if key is not None:
                if key in seen:
                    continue
                seen.add(key)
            unique.append(item)
        return unique

    def _first_raw_artist(self, raw_artists: Any) -> Any | None:
        for artist in self._raw_list(raw_artists):
            if self._normalize_id(artist) is not None:
                return artist
        return None

    def _collection_ids(self, raw_collection: Any, field: str) -> list[str]:
        items = self._raw_list(getattr(raw_collection, field, None))
        ids: list[str] = []
        seen: set[str] = set()
        for item in items:
            key = self._normalize_id(item)
            if key is not None and key not in seen:
                seen.add(key)
                ids.append(key)
        return ids

    async def _fetch_artists_with_releases(
        self, artist_ids: list[str]
    ) -> list[tuple[Any, list[Any]]]:
        """Fetch artists with release summaries, paging beyond 100 releases."""
        fetched: list[tuple[Any, list[Any]]] = []
        for batch in self._batches(artist_ids, _LIBRARY_ARTIST_BATCH):
            try:
                raw_artists = await self._api.get_artists(
                    batch,
                    with_releases=True,
                    releases_limit=_ARTIST_RELEASES_PAGE_SIZE,
                )
            except ZvukNotFoundError:
                continue
            by_id: dict[str, Any] = {}
            for raw_artist in self._raw_list(raw_artists):
                artist_id = self._normalize_id(raw_artist)
                if artist_id is not None and artist_id not in by_id:
                    by_id[artist_id] = raw_artist
            for artist_id in batch:
                raw_artist = by_id.get(artist_id)
                if raw_artist is None:
                    continue
                initial_page = self._raw_list(getattr(raw_artist, "releases", None))
                releases = self._unique_raws(initial_page)
                page = initial_page
                offset = _ARTIST_RELEASES_PAGE_SIZE
                for _ in range(_ARTIST_RELEASES_MAX_PAGES):
                    if len(page) < _ARTIST_RELEASES_PAGE_SIZE:
                        break
                    try:
                        extra_artists = await self._api.get_artists(
                            [artist_id],
                            with_releases=True,
                            releases_limit=_ARTIST_RELEASES_PAGE_SIZE,
                            releases_offset=offset,
                        )
                    except ZvukNotFoundError:
                        break
                    extra_artist = next(
                        (
                            candidate
                            for candidate in self._raw_list(extra_artists)
                            if self._normalize_id(candidate) == artist_id
                        ),
                        None,
                    )
                    if extra_artist is None:
                        break
                    page = self._raw_list(getattr(extra_artist, "releases", None))
                    if not page:
                        break
                    known = {self._normalize_id(release) for release in releases}
                    added = 0
                    for release in page:
                        release_id = self._normalize_id(release)
                        if release_id is None or release_id in known:
                            continue
                        known.add(release_id)
                        releases.append(release)
                        added += 1
                    if added == 0 or len(page) < _ARTIST_RELEASES_PAGE_SIZE:
                        break
                    offset += len(page)
                fetched.append((raw_artist, releases))
        return fetched

    async def _fetch_full_releases(self, release_ids: list[str]) -> dict[str, Any]:
        full_releases: dict[str, Any] = {}
        for batch in self._batches(release_ids, _LIBRARY_RELEASE_BATCH):
            try:
                releases = await self._api.get_releases(batch)
            except ZvukNotFoundError:
                continue
            for release in self._raw_list(releases):
                release_id = self._normalize_id(release)
                if release_id is not None:
                    full_releases[release_id] = release
        return full_releases

    async def _fetch_tracks(self, track_ids: list[str]) -> list[Any]:
        tracks: list[Any] = []
        for batch in self._batches(track_ids, _LIBRARY_TRACK_BATCH):
            try:
                raw_tracks = await self._api.get_tracks(batch)
            except ZvukNotFoundError:
                continue
            by_id: dict[str, Any] = {}
            for raw_track in self._raw_list(raw_tracks):
                track_id = self._normalize_id(raw_track)
                if track_id is not None and track_id not in by_id:
                    by_id[track_id] = raw_track
            for track_id in batch:
                raw_track = by_id.get(track_id)
                if raw_track is not None:
                    tracks.append(raw_track)
        return tracks

    def _release_with_liked_tracks(
        self, raw_release: Any, liked_tracks: list[Any]
    ) -> Any:
        existing = self._raw_list(getattr(raw_release, "tracks", None))
        known = {self._normalize_id(track) for track in existing}
        missing: list[Any] = []
        for track in liked_tracks:
            if track is None:
                continue
            track_id = self._normalize_id(track)
            if track_id is not None and track_id in known:
                continue
            if track_id is not None:
                known.add(track_id)
            missing.append(track)
        if not missing:
            return raw_release
        return SimpleNamespace(
            id=getattr(raw_release, "id", None),
            title=getattr(raw_release, "title", None),
            date=getattr(raw_release, "date", None),
            image=getattr(raw_release, "image", None),
            explicit=getattr(raw_release, "explicit", False),
            artists=getattr(raw_release, "artists", None) or [],
            genres=getattr(raw_release, "genres", None) or [],
            tracks=existing + missing,
        )

    async def get_artist(self, artist_id: str) -> Artist | None:
        raw_id = self._strip_id(artist_id)
        if not raw_id:
            return None
        fetched = await self._fetch_artists_with_releases([raw_id])
        if not fetched:
            return None
        raw, releases = fetched[0]
        release_ids = [
            release_id
            for release in releases
            if (release_id := self._normalize_id(release)) is not None
        ]
        full_map = await self._fetch_full_releases(release_ids)
        return self._to_artist(raw, releases_map=full_map, releases=releases)

    async def get_all_artists(self) -> list[Artist]:
        """Build the artist -> albums -> tracks hierarchy from user likes.

        Zvuk has no full-catalog listing. The library is the user's collection:
        liked artists (with their discographies), liked releases and liked
        tracks. Releases are fetched in batches and discoveries with more than
        100 releases use ``releases_offset`` paging.
        """
        try:
            collection = await self._api.get_collection()
        except ZvukNotFoundError:
            return []
        if collection is None:
            return []
        liked_artist_ids = self._collection_ids(collection, "artists")
        liked_release_ids = self._collection_ids(collection, "releases")
        liked_track_ids = self._collection_ids(collection, "tracks")
        if not liked_artist_ids and not liked_release_ids and not liked_track_ids:
            return []

        fetched_artists = await self._fetch_artists_with_releases(liked_artist_ids)
        raw_artists: dict[str, Any] = {}
        artist_order: list[str] = []
        artist_release_ids: dict[str, list[str]] = {}
        artist_release_seen: dict[str, set[str]] = {}
        release_summaries: dict[str, Any] = {}

        def ensure_artist(raw_artist: Any) -> str | None:
            artist_id = self._normalize_id(raw_artist)
            if artist_id is None:
                return None
            if artist_id not in raw_artists:
                raw_artists[artist_id] = raw_artist
            if artist_id not in artist_release_ids:
                artist_release_ids[artist_id] = []
                artist_release_seen[artist_id] = set()
            if artist_id not in artist_order:
                artist_order.append(artist_id)
            return artist_id

        for raw_artist, summaries in fetched_artists:
            artist_id = ensure_artist(raw_artist)
            if artist_id is None:
                continue
            for summary in summaries:
                release_id = self._normalize_id(summary)
                if release_id is None:
                    continue
                if release_id not in release_summaries:
                    release_summaries[release_id] = summary
                if release_id not in artist_release_seen[artist_id]:
                    artist_release_seen[artist_id].add(release_id)
                    artist_release_ids[artist_id].append(release_id)

        liked_tracks_by_release: dict[str, list[Any]] = {}
        liked_track_release_order: list[str] = []
        track_artist_by_release: dict[str, Any] = {}
        for raw_track in await self._fetch_tracks(liked_track_ids):
            summary = getattr(raw_track, "release", None)
            release_id = self._normalize_id(summary)
            if release_id is None:
                continue
            if release_id not in release_summaries:
                release_summaries[release_id] = summary
            if release_id not in liked_tracks_by_release:
                liked_tracks_by_release[release_id] = []
                liked_track_release_order.append(release_id)
            liked_tracks_by_release[release_id].append(raw_track)
            if release_id not in track_artist_by_release:
                track_artist = self._first_raw_artist(
                    getattr(raw_track, "artists", None)
                )
                if track_artist is not None:
                    track_artist_by_release[release_id] = track_artist

        release_order: list[str] = []
        seen_release_ids: set[str] = set()
        for artist_id in artist_order:
            for release_id in artist_release_ids.get(artist_id, []):
                if release_id not in seen_release_ids:
                    seen_release_ids.add(release_id)
                    release_order.append(release_id)
        for release_id in liked_release_ids:
            if release_id not in seen_release_ids:
                seen_release_ids.add(release_id)
                release_order.append(release_id)
        for release_id in liked_track_release_order:
            if release_id not in seen_release_ids:
                seen_release_ids.add(release_id)
                release_order.append(release_id)

        full_releases = await self._fetch_full_releases(release_order)

        def attach_release(artist_id: str, release_id: str) -> None:
            if release_id in artist_release_seen[artist_id]:
                return
            artist_release_seen[artist_id].add(release_id)
            artist_release_ids[artist_id].append(release_id)

        for release_id in liked_release_ids:
            raw_release = full_releases.get(release_id) or release_summaries.get(
                release_id
            )
            raw_artist = self._first_raw_artist(getattr(raw_release, "artists", None))
            artist_id = ensure_artist(raw_artist) if raw_artist is not None else None
            if artist_id is not None:
                attach_release(artist_id, release_id)

        for release_id in liked_track_release_order:
            raw_artist = track_artist_by_release.get(release_id)
            if raw_artist is None:
                raw_release = full_releases.get(release_id) or release_summaries.get(
                    release_id
                )
                raw_artist = self._first_raw_artist(
                    getattr(raw_release, "artists", None)
                )
            artist_id = ensure_artist(raw_artist) if raw_artist is not None else None
            if artist_id is not None:
                attach_release(artist_id, release_id)

        result: list[Artist] = []
        for artist_id in artist_order:
            raw_artist = raw_artists.get(artist_id)
            if raw_artist is None:
                continue
            release_objects: list[Any] = []
            for release_id in artist_release_ids.get(artist_id, []):
                raw_release = full_releases.get(release_id) or release_summaries.get(
                    release_id
                )
                if raw_release is None:
                    continue
                liked_tracks = liked_tracks_by_release.get(release_id)
                if liked_tracks:
                    raw_release = self._release_with_liked_tracks(
                        raw_release, liked_tracks
                    )
                release_objects.append(raw_release)
            result.append(self._to_artist(raw_artist, releases=release_objects))
        return result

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

    # --- starred ---------------------------------------------------------

    async def get_starred(self) -> list[Track]:
        """Return the user's liked (starred) tracks from Zvuk.

        Zvuk keeps favourites in the user's collection. ``get_liked_tracks``
        returns the complete liked list with only ids, so full track objects
        are resolved via ``get_tracks`` in batches. Missing/unavailable
        tracks are skipped.
        """
        raw_liked = await self._api.get_liked_tracks()
        liked_ids: list[str] = []
        seen: set[str] = set()
        for item in self._raw_list(raw_liked):
            raw_id = self._normalize_id(item)
            if raw_id is None or raw_id in seen:
                continue
            seen.add(raw_id)
            liked_ids.append(raw_id)
        if not liked_ids:
            return []
        raw_tracks = await self._fetch_tracks(liked_ids)
        return [self._to_track(raw) for raw in raw_tracks]

    async def star(self, track_id: str) -> None:
        """Add a track to the user's Zvuk favourites (idempotent)."""
        raw_id = self._strip_id(track_id)
        if not raw_id:
            return
        await self._api.like_track(raw_id)

    async def unstar(self, track_id: str) -> None:
        """Remove a track from the user's Zvuk favourites (idempotent)."""
        raw_id = self._strip_id(track_id)
        if not raw_id:
            return
        await self._api.unlike_track(raw_id)

    # --- playlists -------------------------------------------------------

    @staticmethod
    def _normalize_id(value: Any) -> str | None:
        if value is None or isinstance(value, bool):
            return None
        candidate: str
        if isinstance(value, int):
            candidate = str(value)
        elif isinstance(value, str):
            candidate = value
        else:
            raw = getattr(value, "id", None)
            if raw is None or isinstance(raw, bool):
                return None
            if isinstance(raw, int):
                candidate = str(raw)
            elif isinstance(raw, str):
                candidate = raw
            else:
                return None
        key = candidate.strip()
        return key or None

    async def get_playlists(self) -> list[Playlist]:
        ids: list[str] = []
        seen: set[str] = set()

        def _add_ids(raw_items: Any) -> None:
            if not isinstance(raw_items, (list, tuple)):
                return
            for item in raw_items:
                key = self._normalize_id(item)
                if key is not None and key not in seen:
                    seen.add(key)
                    ids.append(key)

        try:
            items = await self._api.get_user_playlists()
        except ZvukNotFoundError:
            items = []
        _add_ids(items)
        try:
            editorial_ids = await self._api.get_editorial_playlist_ids()
        except ZvukNotFoundError:
            editorial_ids = []
        _add_ids(editorial_ids)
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

    async def _playlist_tracks(
        self, raw_id: str, *, ignore_not_found: bool = True
    ) -> list[Any]:
        tracks: list[Any] = []
        offset = 0
        for _ in range(_PLAYLIST_MAX_PAGES):
            try:
                page = await self._api.get_playlist_tracks(
                    raw_id, limit=_PLAYLIST_PAGE_SIZE, offset=offset
                )
            except ZvukNotFoundError:
                if not ignore_not_found:
                    raise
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

    async def create_playlist(
        self, name: str, *, song_ids: list[str] | None = None
    ) -> Playlist:
        """Create a Zvuk playlist and return its materialized Playlist."""
        raw_song_ids = [
            raw_id for value in (song_ids or []) if (raw_id := self._raw_song_id(value))
        ]
        created = await self._api.create_playlist(name, raw_song_ids)
        created_id = self._normalize_id(created)
        if not created_id:
            raise ZvukAPIError("Zvuk API did not return a playlist id")
        playlist = await self.get_playlist(created_id)
        if playlist is None:
            raise ZvukAPIError("Zvuk playlist was not found after create")
        return playlist

    async def update_playlist(
        self,
        playlist_id: str,
        *,
        name: str | None = None,
        comment: str | None = None,
        song_ids: list[str] | None = None,
        song_indexes_to_add: list[int] | None = None,
        remove_song_ids: list[str] | None = None,
        remove_song_indexes: list[int] | None = None,
    ) -> None:
        """Update a playlist through a full-list replacement on Zvuk.

        Zvuk has no targeted add/remove mutation and no description field;
        ``comment`` is intentionally ignored (not stored).
        """
        raw_id = self._raw_playlist_id(playlist_id)
        if not raw_id:
            raise SubsonicError(70, "Playlist not found")
        try:
            raw_tracks = await self._playlist_tracks(raw_id, ignore_not_found=False)
        except ZvukNotFoundError as exc:
            raise SubsonicError(70, "Playlist not found") from exc
        current = [
            self._raw_song_id(raw_track_id)
            for item in raw_tracks
            if (raw_track_id := self._normalize_id(item))
        ]
        remove_indexes = {
            index for index in (remove_song_indexes or []) if 0 <= index < len(current)
        }
        remove_ids = {
            raw_song_id
            for value in (remove_song_ids or [])
            if (raw_song_id := self._raw_song_id(value))
        }
        updated = [
            track_id
            for index, track_id in enumerate(current)
            if index not in remove_indexes and track_id not in remove_ids
        ]
        additions = [
            raw_song_id
            for value in (song_ids or [])
            if (raw_song_id := self._raw_song_id(value))
        ]
        if song_indexes_to_add is None:
            updated.extend(additions)
        else:
            for position, track_id in enumerate(additions):
                target = (
                    song_indexes_to_add[position]
                    if position < len(song_indexes_to_add)
                    else None
                )
                if target is None or target < 0:
                    updated.append(track_id)
                else:
                    updated.insert(min(target, len(updated)), track_id)
        try:
            await self._api.update_playlist(raw_id, updated, name=name)
        except ZvukNotFoundError as exc:
            raise SubsonicError(70, "Playlist not found") from exc

    async def delete_playlist(self, playlist_id: str) -> None:
        """Delete a Zvuk playlist."""
        raw_id = self._raw_playlist_id(playlist_id)
        if not raw_id:
            raise SubsonicError(70, "Playlist not found")
        try:
            await self._api.delete_playlist(raw_id)
        except ZvukNotFoundError as exc:
            raise SubsonicError(70, "Playlist not found") from exc

    async def close(self) -> None:
        await self._api.close()
