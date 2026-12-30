"""Shared test doubles and model builders for the Zvuk provider tests."""

from __future__ import annotations

import inspect
from types import SimpleNamespace
from typing import Any


class FakeZvukRequest:
    """Stub ``zvuk-music`` request transport recording GraphQL calls."""

    def __init__(self, client: FakeZvukClient) -> None:
        self._client = client

    async def graphql(
        self,
        query: str,
        operation_name: str | None = None,
        variables: dict[str, Any] | None = None,
    ) -> Any:
        return await self._client._record("graphql", query, operation_name, variables)


class FakeZvukClient:
    """Stub ``zvuk-music`` async client recording every call."""

    def __init__(self, **responses: Any) -> None:
        self.responses: dict[str, Any] = responses
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self._request = FakeZvukRequest(self)

    async def _record(self, call_name: str, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((call_name, args, kwargs))
        response = self.responses.get(call_name)
        if isinstance(response, BaseException):
            raise response
        if callable(response):
            result = response(*args, **kwargs)
            if inspect.isawaitable(result):
                return await result
            return result
        return response

    def call_names(self) -> list[str]:
        return [name for name, _, _ in self.calls]

    async def init(self) -> Any:
        return await self._record("init")

    async def search(
        self,
        query: str,
        limit: int = 20,
        tracks: bool = True,
        artists: bool = True,
        releases: bool = True,
        playlists: bool = True,
        podcasts: bool = True,
        episodes: bool = True,
        profiles: bool = True,
        books: bool = True,
    ) -> Any:
        return await self._record(
            "search",
            query,
            limit=limit,
            tracks=tracks,
            artists=artists,
            releases=releases,
            playlists=playlists,
            podcasts=podcasts,
            episodes=episodes,
            profiles=profiles,
            books=books,
        )

    async def get_track(self, track_id: Any) -> Any:
        return await self._record("get_track", track_id)

    async def get_collection(self) -> Any:
        return await self._record("get_collection")

    async def get_liked_tracks(self) -> Any:
        return await self._record("get_liked_tracks")

    async def like_track(self, track_id: Any) -> Any:
        return await self._record("like_track", track_id)

    async def unlike_track(self, track_id: Any) -> Any:
        return await self._record("unlike_track", track_id)

    async def get_tracks(self, track_ids: Any) -> Any:
        return await self._record("get_tracks", track_ids)

    async def get_release(self, release_id: Any) -> Any:
        return await self._record("get_release", release_id)

    async def get_releases(self, release_ids: Any) -> Any:
        return await self._record("get_releases", release_ids)

    async def get_artists(
        self, artist_ids: Any, with_releases: bool = False, **kwargs: Any
    ) -> Any:
        return await self._record(
            "get_artists",
            artist_ids,
            with_releases=with_releases,
            **kwargs,
        )

    async def get_stream_urls(self, track_id: Any) -> Any:
        return await self._record("get_stream_urls", track_id)

    async def get_lyrics(self, track_id: Any) -> Any:
        return await self._record("get_lyrics", track_id)

    async def get_user_playlists(self) -> Any:
        return await self._record("get_user_playlists")

    async def get_editorial_playlist_ids(self) -> Any:
        return await self._record("get_editorial_playlist_ids")

    async def get_playlists(self, playlist_ids: Any) -> Any:
        return await self._record("get_playlists", playlist_ids)

    async def get_playlist(self, playlist_id: Any) -> Any:
        return await self._record("get_playlist", playlist_id)

    async def get_playlist_tracks(
        self, playlist_id: Any, limit: int = 50, offset: int = 0
    ) -> Any:
        return await self._record(
            "get_playlist_tracks",
            playlist_id,
            limit=limit,
            offset=offset,
        )

    async def synthesis_playlist_build(
        self, first_author_id: Any, second_author_id: Any
    ) -> Any:
        return await self._record(
            "synthesis_playlist_build",
            first_author_id,
            second_author_id,
        )

    async def create_playlist(self, name: Any, track_ids: Any = None) -> Any:
        return await self._record("create_playlist", name, track_ids=track_ids)

    async def update_playlist(
        self,
        playlist_id: Any,
        track_ids: Any,
        name: Any = None,
        is_public: Any = None,
    ) -> Any:
        kwargs: dict[str, Any] = {"name": name}
        if is_public is not None:
            kwargs["is_public"] = is_public
        return await self._record("update_playlist", playlist_id, track_ids, **kwargs)

    async def delete_playlist(self, playlist_id: Any) -> Any:
        return await self._record("delete_playlist", playlist_id)


def make_image(src: str = "/static/cover.jpg") -> Any:
    return SimpleNamespace(src=src, h=300, w=300, palette=None, palette_bottom=None)


def make_artist_raw(
    artist_id: str = "20",
    title: str = "Artist One",
    *,
    image_src: str | None = "/static/artist.jpg",
    releases: list[Any] | None = None,
    popular_tracks: list[Any] | None = None,
    related_artists: list[Any] | None = None,
) -> Any:
    return SimpleNamespace(
        id=artist_id,
        title=title,
        image=make_image(image_src) if image_src else None,
        releases=releases or [],
        popular_tracks=popular_tracks,
        related_artists=related_artists or [],
        description=None,
    )


def make_simple_track(
    track_id: str = "100",
    title: str = "Song One",
    *,
    duration: int = 210,
    explicit: bool = False,
    artists: list[Any] | None = None,
    release: Any | None = None,
) -> Any:
    return SimpleNamespace(
        id=track_id,
        title=title,
        duration=duration,
        explicit=explicit,
        artists=(
            artists if artists is not None else [make_artist_raw("20", "Artist One")]
        ),
        release=release,
    )


def make_release_raw(
    release_id: str = "10",
    title: str = "Album One",
    *,
    date: str = "2020-05-01",
    image_src: str | None = "/static/album.jpg",
    tracks: list[Any] | None = None,
    artists: list[Any] | None = None,
    genres: list[Any] | None = None,
) -> Any:
    year = int(date[:4]) if len(date) >= 4 and date[:4].isdigit() else None
    return SimpleNamespace(
        id=release_id,
        title=title,
        date=date,
        type=None,
        image=make_image(image_src) if image_src else None,
        explicit=False,
        artists=(
            artists if artists is not None else [make_artist_raw("20", "Artist One")]
        ),
        tracks=tracks or [],
        genres=genres if genres is not None else [SimpleNamespace(name="Rock")],
        get_year=lambda: year,
    )


def make_track_raw(
    track_id: str = "100",
    title: str = "Song One",
    *,
    duration: int = 210,
    explicit: bool = False,
    artists: list[Any] | None = None,
    release: Any | None = None,
    position: int | None = None,
    genres: list[Any] | None = None,
) -> Any:
    return SimpleNamespace(
        id=track_id,
        title=title,
        duration=duration,
        explicit=explicit,
        artists=(
            artists if artists is not None else [make_artist_raw("20", "Artist One")]
        ),
        release=release if release is not None else make_release_raw(),
        position=position,
        genres=genres or [],
        has_flac=True,
    )


def make_playlist_raw(
    playlist_id: str = "30",
    title: str = "My Playlist",
    *,
    tracks: list[Any] | None = None,
    duration: int = 420,
    is_public: bool = True,
    user_id: str = "user-1",
    description: str | None = "Notes",
    image_src: str | None = "/static/playlist.jpg",
    updated: str = "2025-01-01T00:00:00Z",
) -> Any:
    return SimpleNamespace(
        id=playlist_id,
        title=title,
        user_id=user_id,
        is_public=is_public,
        is_deleted=False,
        description=description,
        duration=duration,
        image=make_image(image_src) if image_src else None,
        updated=updated,
        tracks=tracks or [],
    )


def make_block(items: list[Any]) -> Any:
    return SimpleNamespace(items=items, page=None, score=0.0)


def make_search(
    *,
    tracks: list[Any] | None = None,
    artists: list[Any] | None = None,
    releases: list[Any] | None = None,
) -> Any:
    return SimpleNamespace(
        search_id="search-1",
        tracks=make_block(tracks) if tracks is not None else None,
        artists=make_block(artists) if artists is not None else None,
        releases=make_block(releases) if releases is not None else None,
    )


def make_raw_search_item(
    kind: str, item_id: str, title: str = "Item"
) -> dict[str, Any]:
    artist = {"id": "20", "title": "Artist One", "image": {"src": "/static/artist.jpg"}}
    release = {
        "id": "10",
        "title": "Album One",
        "date": "2020-05-01",
        "image": {"src": "/static/album.jpg"},
        "artists": [artist],
    }
    if kind == "tracks":
        return {
            "id": item_id,
            "title": title,
            "duration": 210,
            "explicit": False,
            "artists": [artist],
            "release": release,
        }
    if kind == "artists":
        return {"id": item_id, "title": title, "image": {"src": "/static/artist.jpg"}}
    if kind == "releases":
        return {
            "id": item_id,
            "title": title,
            "date": "2020-05-01",
            "image": {"src": "/static/album.jpg"},
            "artists": [artist],
        }
    if kind == "playlists":
        return {
            "id": item_id,
            "title": title,
            "image": {"src": "/static/playlist.jpg"},
        }
    raise AssertionError(f"unknown search item kind: {kind}")


def make_search_payload(
    *,
    tracks: list[dict[str, Any]] | None = None,
    tracks_cursor: str | None = None,
    artists: list[dict[str, Any]] | None = None,
    artists_cursor: str | None = None,
    releases: list[dict[str, Any]] | None = None,
    releases_cursor: str | None = None,
    playlists: list[dict[str, Any]] | None = None,
    playlists_cursor: str | None = None,
) -> dict[str, Any]:
    search: dict[str, Any] = {"search_id": "search-1"}
    blocks: tuple[tuple[str, list[dict[str, Any]] | None, str | None], ...] = (
        ("tracks", tracks, tracks_cursor),
        ("artists", artists, artists_cursor),
        ("releases", releases, releases_cursor),
        ("playlists", playlists, playlists_cursor),
    )
    for kind, items, cursor in blocks:
        if items is None:
            continue
        search[kind] = {
            "page": {"total": len(items), "cursor": cursor},
            "score": 1.0,
            "items": items,
        }
    return {"search": search}


def make_stream(
    *,
    mid: str = "",
    high: str | None = None,
    flac: str | None = None,
    flacdrm: str | None = None,
) -> Any:
    return SimpleNamespace(
        expire="2030-01-01T00:00:00Z",
        expire_delta=86400,
        mid=mid,
        high=high,
        flac=flac,
        flacdrm=flacdrm,
    )
