"""Unit tests for ZvukProvider mapping, search, streams, and features."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from subshim.core.models import Album, Artist, Lyrics, Playlist, Quality, Track
from subshim.core.provider import CAPABILITY_METHOD_MAP, ProviderFeature
from subshim.providers.subsonic.api import SubsonicError
from zvuk_music.exceptions import (
    BotDetectedError,
    GraphQLError,
    NotFoundError,
    RateLimitError,
)

from subshim_provider_zvuk.api import (
    ZvukAPIError,
    ZvukConfigError,
    ZvukRateLimitError,
    ZvukUnavailableError,
)
from subshim_provider_zvuk.provider import ZvukProvider
from tests.helpers import (
    FakeZvukClient,
    make_artist_raw,
    make_playlist_raw,
    make_raw_search_item,
    make_release_raw,
    make_search,
    make_search_payload,
    make_simple_track,
    make_track_raw,
)


def _provider(**responses: Any) -> tuple[ZvukProvider, FakeZvukClient]:
    fake = FakeZvukClient(init=None, **responses)
    return ZvukProvider({"token": "tok"}, client=fake), fake


def test_declared_capabilities_are_implemented() -> None:
    expected = frozenset(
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
    assert ZvukProvider.capabilities == expected
    for capability in ZvukProvider.capabilities:
        for method_name in CAPABILITY_METHOD_MAP[capability]:
            assert callable(getattr(ZvukProvider, method_name))


def test_invalid_quality_config_rejected() -> None:
    with pytest.raises(ZvukConfigError):
        ZvukProvider({"token": "tok", "quality": "nope"})


async def test_search_maps_tracks_and_passes_track_only_flags() -> None:
    release = make_release_raw(
        release_id="10",
        title="Album One",
        image_src="/static/album.jpg",
        genres=[SimpleNamespace(name="Rock")],
    )
    raw = make_track_raw(
        track_id="100",
        title="Song One",
        duration=210,
        explicit=True,
        artists=[
            make_artist_raw("20", "Artist One"),
            make_artist_raw("21", "Artist Two"),
        ],
        release=release,
    )
    provider, fake = _provider(
        search=make_search(
            tracks=[
                raw,
                make_track_raw(track_id="101", title="Song Two"),
                make_track_raw(track_id="102", title="Song Three"),
            ]
        )
    )
    tracks = await provider.search("song", limit=2)
    assert len(tracks) == 2
    assert all(isinstance(track, Track) for track in tracks)
    first = tracks[0]
    assert first.id == "zvuk:100"
    assert first.provider == "zvuk"
    assert first.title == "Song One"
    assert first.artist == "Artist One, Artist Two"
    assert first.album == "Album One"
    assert first.album_id == "10"
    assert first.artist_id == "20"
    assert first.album_artist == "Artist One, Artist Two"
    assert first.duration_seconds == 210
    assert first.year == 2020
    assert first.genre == "Rock"
    assert first.explicit is True
    assert first.cover_url == "zvuk:cover:/static/album.jpg"
    assert fake.calls[1][0] == "search"
    assert fake.calls[1][1] == ("song",)
    kwargs = fake.calls[1][2]
    assert kwargs["limit"] == 2
    assert kwargs["tracks"] is True
    assert kwargs["artists"] is False
    assert kwargs["releases"] is False


async def test_search_zero_limit_and_empty_result() -> None:
    provider, fake = _provider(search=make_search(tracks=[]))
    assert await provider.search("q", limit=0) == []
    assert fake.calls == []
    assert await provider.search("q") == []


async def test_search_blank_query_skips_api() -> None:
    provider, fake = _provider(search=make_search(tracks=[]))
    assert await provider.search("") == []
    assert await provider.search("   ") == []
    assert fake.calls == []


async def test_search_normal_query_still_calls_api() -> None:
    provider, fake = _provider(
        search=make_search(tracks=[make_track_raw("101", "Track One")])
    )
    tracks = await provider.search("track")
    assert [track.id for track in tracks] == ["zvuk:101"]
    assert fake.call_names().count("search") == 1


async def test_search_all_maps_three_sections() -> None:
    provider, fake = _provider(
        search=make_search(
            tracks=[
                make_track_raw("101", "Track One"),
                make_track_raw("102", "Track Two"),
            ],
            artists=[
                make_artist_raw("20", "Artist One"),
                make_artist_raw("21", "Artist Two"),
            ],
            releases=[
                make_release_raw("10", "Album One"),
                make_release_raw("11", "Album Two"),
            ],
        )
    )
    result = await provider.search_all("q", limit=1, artist_count=5, album_count=2)
    assert [t.id for t in result.tracks] == ["zvuk:101"]
    assert [a.id for a in result.artists] == ["zvuk:20", "zvuk:21"]
    assert [a.id for a in result.albums] == ["zvuk:10", "zvuk:11"]
    assert isinstance(result.artists[0], Artist)
    kwargs = fake.calls[1][2]
    assert kwargs["limit"] == 5
    assert kwargs["tracks"] is True
    assert kwargs["artists"] is True
    assert kwargs["releases"] is True


async def test_search_all_zero_counts_skips_api() -> None:
    provider, fake = _provider(search=make_search(tracks=[]))
    result = await provider.search_all("q", limit=0, artist_count=0, album_count=0)
    assert result.tracks == []
    assert result.artists == []
    assert result.albums == []
    assert fake.calls == []


async def test_search_all_blank_query_skips_api() -> None:
    provider, fake = _provider(search=make_search(tracks=[]))
    for query in ("", "   "):
        result = await provider.search_all(query)
        assert result.tracks == []
        assert result.artists == []
        assert result.albums == []
    assert fake.calls == []


async def test_search_caps_limit_at_server_max() -> None:
    provider, fake = _provider(
        search=make_search(tracks=[make_track_raw("101", "Track One")])
    )
    tracks = await provider.search("q", limit=500)
    assert [track.id for track in tracks] == ["zvuk:101"]
    assert fake.calls[1][2]["limit"] == 100


async def test_search_all_large_album_count_succeeds_and_caps_limit() -> None:
    provider, fake = _provider(
        search=make_search(
            tracks=[],
            artists=[],
            releases=[
                make_release_raw("10", "Album One"),
                make_release_raw("11", "Album Two"),
            ],
        )
    )
    result = await provider.search_all("q", limit=20, artist_count=10, album_count=500)
    assert [album.id for album in result.albums] == ["zvuk:10", "zvuk:11"]
    kwargs = fake.calls[1][2]
    assert kwargs["limit"] == 100
    assert kwargs["releases"] is True


async def test_search_all_enriches_albums_and_artists_and_memoizes_albums() -> None:
    full_release = make_release_raw(
        "10",
        "Album One",
        tracks=[
            make_simple_track("101", "Track One"),
            make_simple_track("102", "Track Two"),
        ],
    )
    full_artist = make_artist_raw(
        "20",
        "Artist One",
        releases=[
            make_release_raw("10", "Album One"),
            make_release_raw("11", "Album Two"),
            make_release_raw("12", "Album Three"),
        ],
    )
    release_calls: list[list[str]] = []
    artist_calls: list[list[str]] = []

    def get_releases(release_ids: list[str]) -> list[Any]:
        release_calls.append(list(release_ids))
        return [full_release] if "10" in release_ids else []

    def get_artists(artist_ids: list[str], *, with_releases: bool = False) -> list[Any]:
        assert with_releases is True
        artist_calls.append(list(artist_ids))
        return [full_artist] if "20" in artist_ids else []

    provider, _ = _provider(
        search=make_search(
            tracks=[],
            artists=[make_artist_raw("20", "Artist One")],
            releases=[make_release_raw("10", "Album One")],
        ),
        get_releases=get_releases,
        get_artists=get_artists,
    )
    result = await provider.search_all("q", limit=0, artist_count=5, album_count=5)
    assert [album.id for album in result.albums] == ["zvuk:10"]
    assert result.albums[0].title == "Album One"
    assert result.albums[0].track_count == 2
    assert result.albums[0].artist_id == "zvuk:20"
    assert [track.id for track in result.albums[0].tracks] == [
        "zvuk:101",
        "zvuk:102",
    ]
    assert [track.album_id for track in result.albums[0].tracks] == ["10", "10"]
    assert [track.artist_id for track in result.albums[0].tracks] == ["20", "20"]
    assert [artist.id for artist in result.artists] == ["zvuk:20"]
    assert result.artists[0].album_count == 3
    assert release_calls == [["10"]]
    assert artist_calls == [["20"]]
    assert provider._memo_get("album:10") is not None
    assert provider._memo_get("artist:20") is None

    second = await provider.search_all("q", limit=0, artist_count=5, album_count=5)
    assert [album.track_count for album in second.albums] == [2]
    assert [artist.album_count for artist in second.artists] == [3]
    assert release_calls == [["10"]]
    assert artist_calls == [["20"], ["20"]]


async def test_search_all_enrichment_falls_back_for_missing_results() -> None:
    full_release = make_release_raw(
        "10",
        "Full Album",
        tracks=[make_simple_track("101", "Track One")],
    )
    full_artist = make_artist_raw(
        "20",
        "Full Artist",
        releases=[
            make_release_raw("10", "Full Album"),
            make_release_raw("11", "Second Album"),
        ],
    )
    provider, _ = _provider(
        search=make_search(
            tracks=[],
            artists=[
                make_artist_raw("20", "Raw Artist"),
                make_artist_raw("21", "Missing Artist"),
            ],
            releases=[
                make_release_raw("10", "Raw Album"),
                make_release_raw("11", "Missing Album"),
            ],
        ),
        get_releases=lambda release_ids: [full_release],
        get_artists=lambda artist_ids, **kwargs: [full_artist],
    )
    result = await provider.search_all("q", limit=0, artist_count=5, album_count=5)
    assert [album.id for album in result.albums] == ["zvuk:10", "zvuk:11"]
    assert [album.title for album in result.albums] == [
        "Full Album",
        "Missing Album",
    ]
    assert [album.track_count for album in result.albums] == [1, 0]
    assert [artist.id for artist in result.artists] == ["zvuk:20", "zvuk:21"]
    assert [artist.name for artist in result.artists] == [
        "Full Artist",
        "Missing Artist",
    ]
    assert [artist.album_count for artist in result.artists] == [2, 0]


async def test_search_all_enrichment_degrades_to_raw_on_api_failure() -> None:
    provider, _ = _provider(
        search=make_search(
            tracks=[],
            artists=[make_artist_raw("20", "Artist One")],
            releases=[make_release_raw("10", "Album One")],
        ),
        get_releases=NotFoundError("missing"),
        get_artists=NotFoundError("missing"),
    )
    result = await provider.search_all("q", limit=0, artist_count=5, album_count=5)
    assert [album.id for album in result.albums] == ["zvuk:10"]
    assert result.albums[0].title == "Album One"
    assert result.albums[0].track_count == 0
    assert [artist.id for artist in result.artists] == ["zvuk:20"]
    assert result.artists[0].name == "Artist One"
    assert result.artists[0].album_count == 0


async def test_get_track_strips_prefix_and_handles_not_found() -> None:
    provider, fake = _provider(get_track=make_track_raw("100", "Song One"))
    track = await provider.get_track("zvuk:100")
    assert track is not None
    assert track.id == "zvuk:100"
    assert track.album_id == "10"
    assert track.artist_id == "20"
    assert fake.calls[1] == ("get_track", ("100",), {})

    assert await provider.get_track("") is None
    assert await provider.get_track("zvuk:") is None
    assert fake.call_names().count("get_track") == 1

    missing, _ = _provider(get_track=NotFoundError("missing"))
    assert await missing.get_track("zvuk:404") is None
    none_provider, _ = _provider(get_track=None)
    assert await none_provider.get_track("zvuk:404") is None


async def test_get_track_fills_genre_and_track_number_from_release() -> None:
    summary = make_release_raw("10", "Summary", genres=[])
    raw_track = make_track_raw("102", "Second Song", release=summary)
    full_release = make_release_raw(
        "10",
        "Full Album",
        genres=[SimpleNamespace(name="Rock")],
        tracks=[
            make_simple_track("101", "First Song"),
            make_simple_track("102", "Second Song"),
            make_simple_track("103", "Third Song"),
        ],
    )
    provider, fake = _provider(get_track=raw_track, get_release=full_release)
    track = await provider.get_track("zvuk:102")
    assert track is not None
    assert track.genre == "Rock"
    assert track.track_number == 2
    assert track.album == "Full Album"
    assert fake.call_names().count("get_release") == 1


async def test_get_track_memoizes_release_fetch() -> None:
    summary = make_release_raw("10", "Summary", genres=[])
    raw_track = make_track_raw("102", "Second Song", release=summary)
    full_release = make_release_raw(
        "10",
        "Full Album",
        genres=[SimpleNamespace(name="Pop")],
        tracks=[
            make_simple_track("101", "First Song"),
            make_simple_track("102", "Second Song"),
        ],
    )
    provider, fake = _provider(get_track=raw_track, get_release=full_release)
    first = await provider.get_track("zvuk:102")
    second = await provider.get_track("zvuk:102")
    assert first is not None and second is not None
    assert first.genre == "Pop"
    assert second.genre == "Pop"
    assert second.track_number == 2
    assert fake.call_names().count("get_release") == 1


async def test_get_track_release_fetch_failure_degrades() -> None:
    summary = make_release_raw("10", "Summary", genres=[])
    raw_track = make_track_raw("102", "Second Song", release=summary)
    for failure in (NotFoundError("missing"), GraphQLError("broken")):
        provider, _ = _provider(get_track=raw_track, get_release=failure)
        track = await provider.get_track("zvuk:102")
        assert track is not None
        assert track.id == "zvuk:102"
        assert track.genre is None
        assert track.track_number is None


async def test_get_track_with_genre_and_position_skips_release_fetch() -> None:
    raw_track = make_track_raw(
        "102",
        "Second Song",
        genres=[SimpleNamespace(name="Jazz")],
        position=4,
    )
    provider, fake = _provider(get_track=raw_track)
    track = await provider.get_track("zvuk:102")
    assert track is not None
    assert track.genre == "Jazz"
    assert track.track_number == 4
    assert fake.call_names().count("get_release") == 0


async def test_get_album_maps_release_and_tracks() -> None:
    release = make_release_raw(
        release_id="10",
        title="Album One",
        date="2019-03-04",
        image_src="/static/album.jpg",
        genres=[SimpleNamespace(name="Pop")],
        tracks=[
            make_simple_track("101", "First"),
            make_simple_track("102", "Second"),
        ],
    )
    provider, fake = _provider(get_release=release)
    album = await provider.get_album("zvuk:10")
    assert album is not None
    assert album.id == "zvuk:10"
    assert album.provider == "zvuk"
    assert album.title == "Album One"
    assert album.artist == "Artist One"
    assert album.artist_id == "zvuk:20"
    assert album.year == 2019
    assert album.genre == "Pop"
    assert album.cover_url == "zvuk:cover:/static/album.jpg"
    assert album.track_count == 2
    assert album.duration_seconds == 420
    assert [t.id for t in album.tracks] == ["zvuk:101", "zvuk:102"]
    assert [t.track_number for t in album.tracks] == [1, 2]
    assert album.tracks[0].album == "Album One"
    assert album.tracks[0].album_id == "10"
    assert album.tracks[0].artist_id == "20"
    assert album.tracks[0].cover_url == "zvuk:cover:/static/album.jpg"
    assert fake.calls[1] == ("get_release", ("10",), {})

    assert await provider.get_album("") is None
    missing, _ = _provider(get_release=NotFoundError("missing"))
    assert await missing.get_album("zvuk:404") is None


@pytest.mark.parametrize(
    "album_id",
    ["10", "zvuk:10", "album:10", "zvuk:album:10", "zvuk:album:zvuk:10"],
)
async def test_get_album_accepts_canonical_prefixed_ids(album_id: str) -> None:
    release = make_release_raw(release_id="10", title="Album One")
    provider, fake = _provider(get_release=release)
    album = await provider.get_album(album_id)
    assert album is not None
    assert album.id == "zvuk:10"
    assert fake.calls[1] == ("get_release", ("10",), {})


async def test_get_artist_maps_releases_with_track_lists() -> None:
    artist_raw = make_artist_raw(
        "20",
        "Artist One",
        releases=[SimpleNamespace(id="10")],
        popular_tracks=[],
    )
    release = make_release_raw(
        "10",
        "Album One",
        tracks=[
            make_simple_track("101", "First"),
            make_simple_track("102", "Second"),
        ],
    )
    provider, fake = _provider(get_artists=[artist_raw], get_releases=[release])
    artist = await provider.get_artist("zvuk:20")
    assert artist is not None
    assert artist.id == "zvuk:20"
    assert artist.provider == "zvuk"
    assert artist.name == "Artist One"
    assert artist.cover_url == "zvuk:cover:/static/artist.jpg"
    assert artist.artist_image_url == "zvuk:cover:/static/artist.jpg"
    assert artist.album_count == 1
    assert artist.track_count == 2
    assert len(artist.albums) == 1
    album = artist.albums[0]
    assert album.id == "zvuk:10"
    assert album.artist_id == "zvuk:20"
    assert [t.id for t in album.tracks] == ["zvuk:101", "zvuk:102"]
    assert fake.calls[1] == (
        "get_artists",
        (["20"],),
        {"with_releases": True, "releases_limit": 100},
    )
    assert fake.calls[2] == ("get_releases", (["10"],), {})

    assert await provider.get_artist("") is None
    empty, fake_empty = _provider(get_artists=[])
    assert await empty.get_artist("zvuk:404") is None
    assert fake_empty.call_names().count("get_releases") == 0
    missing, _ = _provider(get_artists=NotFoundError("missing"))
    assert await missing.get_artist("zvuk:404") is None


@pytest.mark.parametrize(
    "artist_id",
    ["20", "zvuk:20", "artist:20", "zvuk:artist:20", "zvuk:artist:zvuk:20"],
)
async def test_get_artist_accepts_canonical_prefixed_ids(artist_id: str) -> None:
    artist_raw = make_artist_raw("20", "Artist One")
    provider, fake = _provider(get_artists=[artist_raw], get_releases=[])
    artist = await provider.get_artist(artist_id)
    assert artist is not None
    assert artist.id == "zvuk:20"
    assert fake.calls[1] == (
        "get_artists",
        (["20"],),
        {"with_releases": True, "releases_limit": 100},
    )


async def test_get_artist_uses_popular_track_count_when_present() -> None:
    artist_raw = make_artist_raw(
        "20",
        "Artist One",
        popular_tracks=[
            make_simple_track("101", "First"),
            make_simple_track("102", "Second"),
            make_simple_track("103", "Third"),
        ],
    )
    provider, _ = _provider(get_artists=[artist_raw])
    artist = await provider.get_artist("zvuk:20")
    assert artist is not None
    assert artist.track_count == 3


async def test_search_page_slices_sections_with_fixed_limit() -> None:
    payload = make_search_payload(
        tracks=[
            make_raw_search_item("tracks", str(1000 + i), f"Track {i}")
            for i in range(4)
        ],
        artists=[
            make_raw_search_item("artists", str(2000 + i), f"Artist {i}")
            for i in range(3)
        ],
        releases=[
            make_raw_search_item("releases", str(3000 + i), f"Album {i}")
            for i in range(3)
        ],
    )
    provider, fake = _provider(graphql=payload)
    result = await provider.search_page(
        "query",
        song_count=2,
        song_offset=1,
        artist_count=2,
        artist_offset=1,
        album_count=2,
        album_offset=1,
    )
    assert [track.id for track in result.tracks] == ["zvuk:1001", "zvuk:1002"]
    assert [track.album_id for track in result.tracks] == ["10", "10"]
    assert [track.artist_id for track in result.tracks] == ["20", "20"]
    assert [artist.id for artist in result.artists] == ["zvuk:2001", "zvuk:2002"]
    assert [album.id for album in result.albums] == ["zvuk:3001", "zvuk:3002"]
    assert isinstance(result.tracks[0], Track)
    assert isinstance(result.artists[0], Artist)
    assert all(isinstance(album, Album) for album in result.albums)
    graphql_variables = [args[2] for name, args, _ in fake.calls if name == "graphql"]
    assert graphql_variables == [
        {
            "query": "query",
            "limit": 100,
            "tracks": True,
            "artists": False,
            "releases": False,
            "playlists": False,
        },
        {
            "query": "query",
            "limit": 100,
            "tracks": False,
            "artists": True,
            "releases": False,
            "playlists": False,
        },
        {
            "query": "query",
            "limit": 100,
            "tracks": False,
            "artists": False,
            "releases": True,
            "playlists": False,
        },
    ]


async def test_search_page_blank_query_zero_counts_and_negative_offsets() -> None:
    payload = make_search_payload(
        tracks=[make_raw_search_item("tracks", "1000", "Track 0")],
        artists=[make_raw_search_item("artists", "2000", "Artist 0")],
        releases=[make_raw_search_item("releases", "3000", "Album 0")],
    )
    provider, fake = _provider(graphql=payload)

    blank = await provider.search_page(
        "  ", song_count=5, artist_count=5, album_count=5
    )
    assert blank.tracks == []
    assert blank.artists == []
    assert blank.albums == []
    assert fake.calls == []

    zero = await provider.search_page(
        "query", song_count=0, artist_count=0, album_count=0
    )
    assert zero.tracks == []
    assert zero.artists == []
    assert zero.albums == []
    assert fake.calls == []

    result = await provider.search_page(
        "query",
        song_count=1,
        song_offset=-5,
        artist_count=-1,
        album_count=1,
        album_offset=-2,
    )
    assert [track.id for track in result.tracks] == ["zvuk:1000"]
    assert result.artists == []
    assert [album.id for album in result.albums] == ["zvuk:3000"]
    graphql_variables = [args[2] for name, args, _ in fake.calls if name == "graphql"]
    assert len(graphql_variables) == 2
    assert graphql_variables[0]["tracks"] is True
    assert graphql_variables[1]["releases"] is True


async def test_search_page_walks_cursor_dedupes_and_ignores_total() -> None:
    pages = [
        make_search_payload(
            tracks=[
                make_raw_search_item("tracks", "1000", "Track 0"),
                make_raw_search_item("tracks", "1001", "Track 1"),
            ],
            tracks_cursor="c1",
        ),
        make_search_payload(
            tracks=[
                make_raw_search_item("tracks", "1001", "Track 1"),
                make_raw_search_item("tracks", "1002", "Track 2"),
            ],
            tracks_cursor="c2",
        ),
        make_search_payload(tracks=[make_raw_search_item("tracks", "1003", "Track 3")]),
    ]
    for index, page in enumerate(pages):
        page["search"]["tracks"]["page"]["total"] = 999 - index

    def respond(
        query: str,
        operation_name: str | None,
        variables: dict[str, Any],
    ) -> dict[str, Any]:
        assert operation_name == "search"
        assert query
        assert variables["tracks"] is True
        assert variables["artists"] is False
        assert variables["releases"] is False
        assert variables["limit"] == 100
        cursor = variables.get("trackCursor")
        if cursor is None:
            return pages[0]
        if cursor == "c1":
            return pages[1]
        if cursor == "c2":
            return pages[2]
        raise AssertionError(f"unexpected cursor: {cursor}")

    provider, fake = _provider(graphql=respond)
    result = await provider.search_page(
        "query", song_count=2, song_offset=2, artist_count=0, album_count=0
    )
    assert [track.id for track in result.tracks] == ["zvuk:1002", "zvuk:1003"]
    graphql_variables = [args[2] for name, args, _ in fake.calls if name == "graphql"]
    assert [variables.get("trackCursor") for variables in graphql_variables] == [
        None,
        "c1",
        "c2",
    ]


async def test_search_page_stops_on_repeated_cursor() -> None:
    payload = make_search_payload(
        tracks=[
            make_raw_search_item("tracks", "1000", "Track 0"),
            make_raw_search_item("tracks", "1001", "Track 1"),
        ],
        tracks_cursor="same",
    )
    provider, fake = _provider(graphql=payload)
    result = await provider.search_page(
        "query", song_count=2, song_offset=2, artist_count=0, album_count=0
    )
    assert result.tracks == []
    graphql_variables = [args[2] for name, args, _ in fake.calls if name == "graphql"]
    assert len(graphql_variables) == 2
    assert graphql_variables[0].get("trackCursor") is None
    assert graphql_variables[1].get("trackCursor") == "same"


def _artists_provider(
    releases: list[Any],
    *,
    get_artists: Any,
    playlist_ids: list[str] | None = None,
) -> tuple[ZvukProvider, FakeZvukClient]:
    pool_tracks = [
        SimpleNamespace(release={"id": getattr(release, "id", None)})
        for release in releases
    ]
    return _provider(
        get_editorial_playlist_ids=playlist_ids or ["ed0"],
        get_playlist_tracks=pool_tracks,
        get_releases=releases,
        get_artists=get_artists,
    )


async def test_get_all_artists_groups_editorial_artists_in_order() -> None:
    releases = [
        make_release_raw("r1", "Album One", artists=[make_artist_raw("a1", "One")]),
        make_release_raw("r2", "Album Two", artists=[make_artist_raw("a2", "Two")]),
        make_release_raw("r3", "Album Three", artists=[make_artist_raw("a1", "One")]),
        make_release_raw("r4", "No Artist", artists=[]),
    ]
    artist_calls: list[list[str]] = []
    artist_two = make_artist_raw(
        "a2",
        "Two",
        releases=[make_release_raw("r2", "Album Two")],
    )
    artist_one = make_artist_raw(
        "a1",
        "One",
        releases=[
            make_release_raw("r1", "Album One"),
            make_release_raw("r3", "Album Three"),
        ],
    )

    def get_artists(artist_ids: list[str], *, with_releases: bool = False) -> list[Any]:
        assert with_releases is True
        artist_calls.append(list(artist_ids))
        return [artist_two, artist_one]

    provider, fake = _artists_provider(releases, get_artists=get_artists)
    artists = await provider.get_all_artists()
    assert [artist.id for artist in artists] == ["zvuk:a1", "zvuk:a2"]
    assert [artist.album_count for artist in artists] == [2, 1]
    assert [album.id for album in artists[0].albums] == ["zvuk:r1", "zvuk:r3"]
    assert artist_calls == [["a1", "a2"]]
    get_artists_calls = [
        (args, kwargs) for name, args, kwargs in fake.calls if name == "get_artists"
    ]
    assert get_artists_calls == [
        ((["a1", "a2"],), {"with_releases": True}),
    ]


async def test_get_all_artists_falls_back_when_artist_missing_or_api_fails() -> None:
    releases = [
        make_release_raw("r1", "Album One", artists=[make_artist_raw("a1", "One")]),
        make_release_raw("r2", "Album Two", artists=[make_artist_raw("a2", "Two")]),
    ]
    artist_one = make_artist_raw(
        "a1",
        "One",
        releases=[make_release_raw("r1", "Album One")],
    )
    provider, _ = _artists_provider(
        releases,
        get_artists=lambda artist_ids, **kwargs: [artist_one],
    )
    artists = await provider.get_all_artists()
    assert [artist.id for artist in artists] == ["zvuk:a1", "zvuk:a2"]
    assert [artist.album_count for artist in artists] == [1, 1]
    assert artists[1].provider == "zvuk"
    assert artists[1].name == "Two"
    assert artists[1].cover_url == "zvuk:cover:/static/album.jpg"

    failing, _ = _artists_provider(
        releases,
        get_artists=NotFoundError("missing"),
    )
    fallback = await failing.get_all_artists()
    assert [artist.id for artist in fallback] == ["zvuk:a1", "zvuk:a2"]
    assert [artist.album_count for artist in fallback] == [1, 1]
    assert [artist.name for artist in fallback] == ["One", "Two"]


async def test_get_all_artists_memoizes_cold_and_warm() -> None:
    releases = [
        make_release_raw("r1", "Album One", artists=[make_artist_raw("a1", "One")]),
    ]
    artist_one = make_artist_raw(
        "a1",
        "One",
        releases=[make_release_raw("r1", "Album One")],
    )
    provider, fake = _artists_provider(
        releases,
        get_artists=lambda artist_ids, **kwargs: [artist_one],
    )
    cold = await provider.get_all_artists()
    assert [artist.id for artist in cold] == ["zvuk:a1"]
    assert provider._memo_get("editorial:artists") is not None
    assert provider._memo_get("editorial:albums") is not None
    calls_after_cold = len(fake.calls)
    assert calls_after_cold > 1

    warm = await provider.get_all_artists()
    assert [artist.id for artist in warm] == ["zvuk:a1"]
    assert len(fake.calls) == calls_after_cold


async def test_get_all_artists_empty_editorial_pool_skips_artist_lookup() -> None:
    def get_artists(artist_ids: list[str], *, with_releases: bool = False) -> list[Any]:
        raise AssertionError("get_artists must not be called without artists")

    provider, fake = _provider(
        get_editorial_playlist_ids=[],
        get_artists=get_artists,
    )
    assert await provider.get_all_artists() == []
    assert "get_artists" not in fake.call_names()
    assert provider._memo_get("editorial:artists") == []


async def test_get_artist_pages_releases_beyond_100() -> None:
    first_summaries = [SimpleNamespace(id=f"r{index:03d}") for index in range(100)]
    extra_summaries = [SimpleNamespace(id="r100")]
    get_artists_calls: list[dict[str, Any]] = []

    def fake_get_artists(
        artist_ids: list[str],
        *,
        with_releases: bool = False,
        **kwargs: Any,
    ) -> list[Any]:
        assert artist_ids == ["a1"]
        assert with_releases is True
        get_artists_calls.append(dict(kwargs))
        offset = kwargs.get("releases_offset", 0)
        summaries = first_summaries if offset == 0 else extra_summaries
        return [make_artist_raw("a1", "Prolific", releases=summaries)]

    provider, _ = _provider(get_artists=fake_get_artists, get_releases=[])
    artist = await provider.get_artist("zvuk:a1")
    assert artist is not None
    assert artist.album_count == 101
    assert get_artists_calls == [
        {"releases_limit": 100},
        {"releases_limit": 100, "releases_offset": 100},
    ]


async def test_lyrics_synced_lrc_parsing() -> None:
    raw = SimpleNamespace(
        lyrics=(
            "[00:01.50]Hello\n[01:02.123][01:03.00]World\n[ar:ignored]\n[00:04.00]   \n"
        ),
        is_synced=True,
    )
    provider, _ = _provider(get_lyrics=raw)
    lyrics = await provider.get_lyrics("zvuk:100")
    assert lyrics is not None
    assert isinstance(lyrics, Lyrics)
    assert lyrics.synced is True
    assert [(line.text, line.start) for line in lyrics.lines] == [
        ("Hello", 1500),
        ("World", 62123),
        ("World", 63000),
    ]


async def test_lyrics_plain_and_malformed_fallback() -> None:
    provider, _ = _provider(
        get_lyrics=SimpleNamespace(lyrics="line one\nline two", is_synced=False)
    )
    lyrics = await provider.get_lyrics("zvuk:100")
    assert lyrics is not None
    assert lyrics.synced is False
    assert [(line.text, line.start) for line in lyrics.lines] == [
        ("line one\nline two", None)
    ]

    malformed, _ = _provider(
        get_lyrics=SimpleNamespace(lyrics="no timestamps here", is_synced=True)
    )
    fallback = await malformed.get_lyrics("zvuk:100")
    assert fallback is not None
    assert fallback.synced is False
    assert fallback.lines[0].text == "no timestamps here"


async def test_lyrics_errors_are_isolated_and_empty_returns_none() -> None:
    for response in (
        None,
        SimpleNamespace(lyrics="", is_synced=False),
        NotFoundError("missing"),
        BotDetectedError("bot"),
    ):
        provider, _ = _provider(get_lyrics=response)
        assert await provider.get_lyrics("zvuk:100") is None
    empty, fake = _provider(get_lyrics=None)
    assert await empty.get_lyrics("") is None
    assert fake.calls == []

    no_token = ZvukProvider({})
    with pytest.raises(ZvukConfigError, match="SUBSHIM_ZVUK_TOKEN"):
        await no_token.get_lyrics("zvuk:100")


async def test_get_playlists_maps_metadata_and_dedupes_ids() -> None:
    raw_playlists = [
        make_playlist_raw(
            "30",
            "My Playlist",
            tracks=[SimpleNamespace(id="1"), SimpleNamespace(id="2")],
            duration=420,
            is_public=False,
            user_id="u-1",
            description="Notes",
            updated="2025-01-01T00:00:00Z",
        ),
        make_playlist_raw(
            "31",
            "Other",
            tracks=[],
            duration=0,
            image_src=None,
            description=None,
        ),
    ]
    provider, fake = _provider(
        get_user_playlists=[
            SimpleNamespace(id="30"),
            SimpleNamespace(id="31"),
            SimpleNamespace(id="30"),
        ],
        get_editorial_playlist_ids=[],
        get_playlists=raw_playlists,
    )
    playlists = await provider.get_playlists()
    assert len(playlists) == 2
    assert all(isinstance(item, Playlist) for item in playlists)
    first = playlists[0]
    assert first.id == "zvuk:30"
    assert first.provider == "zvuk"
    assert first.name == "My Playlist"
    assert first.comment == "Notes"
    assert first.owner == "u-1"
    assert first.public is False
    assert first.song_count == 2
    assert first.duration_seconds == 420
    assert first.changed == "2025-01-01T00:00:00Z"
    assert first.cover_url == "zvuk:cover:/static/playlist.jpg"
    assert first.entries == []
    assert fake.calls[1] == ("get_user_playlists", (), {})
    assert fake.calls[2] == ("get_editorial_playlist_ids", (), {})
    assert fake.calls[3] == ("get_playlists", (["30", "31"],), {})
    assert playlists[1].cover_url is None

    empty, fake_empty = _provider(
        get_user_playlists=[],
        get_editorial_playlist_ids=[],
    )
    assert await empty.get_playlists() == []
    assert fake_empty.call_names().count("get_playlists") == 0
    missing, _ = _provider(
        get_user_playlists=NotFoundError("missing"),
        get_editorial_playlist_ids=[],
    )
    assert await missing.get_playlists() == []


async def test_get_playlists_merges_user_then_editorial_with_dedupe() -> None:
    raw_playlists = [
        make_playlist_raw("30", "User"),
        make_playlist_raw("40", "Editorial"),
        make_playlist_raw("41", "Editorial Two"),
    ]
    provider, fake = _provider(
        get_user_playlists=[SimpleNamespace(id="30")],
        get_editorial_playlist_ids=["40", "30", "41", "40"],
        get_playlists=raw_playlists,
    )
    playlists = await provider.get_playlists()
    assert [item.id for item in playlists] == ["zvuk:30", "zvuk:40", "zvuk:41"]
    assert fake.calls[3] == ("get_playlists", (["30", "40", "41"],), {})


async def test_get_playlists_only_editorial() -> None:
    provider, fake = _provider(
        get_user_playlists=[],
        get_editorial_playlist_ids=["40"],
        get_playlists=[make_playlist_raw("40", "Editorial")],
    )
    playlists = await provider.get_playlists()
    assert [item.id for item in playlists] == ["zvuk:40"]
    assert fake.calls[3] == ("get_playlists", (["40"],), {})


async def test_get_playlists_only_user() -> None:
    provider, fake = _provider(
        get_user_playlists=[SimpleNamespace(id="30")],
        get_editorial_playlist_ids=[],
        get_playlists=[make_playlist_raw("30", "User")],
    )
    playlists = await provider.get_playlists()
    assert [item.id for item in playlists] == ["zvuk:30"]
    assert fake.calls[3] == ("get_playlists", (["30"],), {})


async def test_get_playlists_tolerates_editorial_source_failure() -> None:
    provider, fake = _provider(
        get_user_playlists=[SimpleNamespace(id="30")],
        get_editorial_playlist_ids=NotFoundError("missing"),
        get_playlists=[make_playlist_raw("30", "User")],
    )
    playlists = await provider.get_playlists()
    assert [item.id for item in playlists] == ["zvuk:30"]
    assert fake.calls[3] == ("get_playlists", (["30"],), {})

    only_editorial, _ = _provider(
        get_user_playlists=NotFoundError("missing"),
        get_editorial_playlist_ids=["40"],
        get_playlists=[make_playlist_raw("40", "Editorial")],
    )
    playlists = await only_editorial.get_playlists()
    assert [item.id for item in playlists] == ["zvuk:40"]


async def test_get_playlists_surfaces_int_editorial_ids() -> None:
    provider, fake = _provider(
        get_user_playlists=[],
        get_editorial_playlist_ids=[6203698, 6203699],
        get_playlists=[
            make_playlist_raw("6203698", "Рок-хиты: 1994"),
            make_playlist_raw("6203699", "Second"),
        ],
    )
    playlists = await provider.get_playlists()
    assert [item.id for item in playlists] == ["zvuk:6203698", "zvuk:6203699"]
    assert playlists[0].name == "Рок-хиты: 1994"
    assert fake.calls[3] == ("get_playlists", (["6203698", "6203699"],), {})


async def test_get_playlists_mixes_int_and_str_editorial_ids() -> None:
    provider, fake = _provider(
        get_user_playlists=[],
        get_editorial_playlist_ids=[6203698, "6203699", 6203700],
        get_playlists=[
            make_playlist_raw("6203698", "One"),
            make_playlist_raw("6203699", "Two"),
            make_playlist_raw("6203700", "Three"),
        ],
    )
    playlists = await provider.get_playlists()
    assert [item.id for item in playlists] == [
        "zvuk:6203698",
        "zvuk:6203699",
        "zvuk:6203700",
    ]
    assert fake.calls[3] == (
        "get_playlists",
        (["6203698", "6203699", "6203700"],),
        {},
    )


async def test_get_playlists_user_items_with_int_ids() -> None:
    provider, fake = _provider(
        get_user_playlists=[SimpleNamespace(id=30), SimpleNamespace(id=31)],
        get_editorial_playlist_ids=[],
        get_playlists=[
            make_playlist_raw("30", "User One"),
            make_playlist_raw("31", "User Two"),
        ],
    )
    playlists = await provider.get_playlists()
    assert [item.id for item in playlists] == ["zvuk:30", "zvuk:31"]
    assert fake.calls[3] == ("get_playlists", (["30", "31"],), {})


async def test_get_playlists_dedupes_int_and_str_duplicates() -> None:
    provider, fake = _provider(
        get_user_playlists=[SimpleNamespace(id=30), "30", SimpleNamespace(id="30")],
        get_editorial_playlist_ids=[30, "30", "40"],
        get_playlists=[
            make_playlist_raw("30", "User"),
            make_playlist_raw("40", "Editorial"),
        ],
    )
    playlists = await provider.get_playlists()
    assert [item.id for item in playlists] == ["zvuk:30", "zvuk:40"]
    assert fake.calls[3] == ("get_playlists", (["30", "40"],), {})


async def test_get_playlists_ignores_invalid_ids() -> None:
    provider, fake = _provider(
        get_user_playlists=[
            None,
            "",
            "   ",
            True,
            [],
            {"id": "77"},
            SimpleNamespace(id=None),
            SimpleNamespace(id=[1]),
            SimpleNamespace(id=True),
            SimpleNamespace(id="30"),
        ],
        get_editorial_playlist_ids=[
            None,
            "",
            True,
            {"id": "88"},
            SimpleNamespace(id=[]),
            SimpleNamespace(id=40),
        ],
        get_playlists=[
            make_playlist_raw("30", "User"),
            make_playlist_raw("40", "Editorial"),
        ],
    )
    playlists = await provider.get_playlists()
    assert [item.id for item in playlists] == ["zvuk:30", "zvuk:40"]
    assert fake.calls[3] == ("get_playlists", (["30", "40"],), {})


async def test_get_playlist_hydrates_tracks_with_paging() -> None:
    all_tracks = [make_track_raw(str(i + 1), f"Song {i + 1}") for i in range(52)]

    def playlist_tracks(
        playlist_id: str, *, limit: int = 50, offset: int = 0
    ) -> list[Any]:
        assert playlist_id == "30"
        return all_tracks[offset : offset + limit]

    raw_playlist = make_playlist_raw(
        "30",
        "Paged",
        tracks=[SimpleNamespace(id=str(i + 1)) for i in range(52)],
        duration=9000,
    )
    provider, fake = _provider(
        get_playlist=raw_playlist,
        get_playlist_tracks=playlist_tracks,
    )
    playlist = await provider.get_playlist("zvuk:30")
    assert playlist is not None
    assert playlist.id == "zvuk:30"
    assert playlist.song_count == 52
    assert playlist.duration_seconds == 9000
    assert len(playlist.entries) == 52
    assert playlist.entries[0].id == "zvuk:1"
    assert playlist.entries[0].album_id == "10"
    assert playlist.entries[0].artist_id == "20"
    assert playlist.entries[-1].title == "Song 52"
    track_calls = [call for call in fake.calls if call[0] == "get_playlist_tracks"]
    assert [call[2]["offset"] for call in track_calls] == [0, 50]
    assert all(call[2]["limit"] == 50 for call in track_calls)

    assert await provider.get_playlist("") is None
    missing, _ = _provider(get_playlist=NotFoundError("missing"))
    assert await missing.get_playlist("zvuk:404") is None
    none_provider, _ = _provider(get_playlist=None)
    assert await none_provider.get_playlist("zvuk:404") is None


async def test_stream_missing_token_is_config_error() -> None:
    provider = ZvukProvider({})
    with pytest.raises(ZvukConfigError, match="SUBSHIM_ZVUK_TOKEN"):
        await provider.open_stream("zvuk:100")


async def test_stream_empty_track_id_raises_value_error() -> None:
    provider, _ = _provider(get_stream_urls=[])
    with pytest.raises(ValueError, match="Empty Zvuk track id"):
        await provider.open_stream("zvuk:")


async def test_stream_not_found_is_unavailable() -> None:
    provider, _ = _provider(get_stream_urls=NotFoundError("missing"))
    with pytest.raises(ZvukUnavailableError, match="No playable"):
        await provider.open_stream("zvuk:404")


async def test_close_closes_http_client() -> None:
    http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: httpx.Response(200))
    )
    provider = ZvukProvider({"token": "tok"}, http_client=http)
    assert not http.is_closed
    await provider.close()
    assert http.is_closed


async def test_get_starred_resolves_liked_ids_and_maps_tracks() -> None:
    tracks = [make_track_raw("100", "Song One"), make_track_raw("101", "Song Two")]

    def get_tracks(track_ids: list[str]) -> list[Any]:
        assert track_ids == ["100", "101"]
        return tracks

    provider, fake = _provider(
        get_liked_tracks=[SimpleNamespace(id="100"), SimpleNamespace(id="101")],
        get_tracks=get_tracks,
    )
    result = await provider.get_starred()
    assert [track.id for track in result] == ["zvuk:100", "zvuk:101"]
    assert [track.title for track in result] == ["Song One", "Song Two"]
    assert all(isinstance(track, Track) for track in result)
    assert [call for call in fake.calls if call[0] != "init"] == [
        ("get_liked_tracks", (), {}),
        ("get_tracks", (["100", "101"],), {}),
    ]


async def test_get_starred_dedupes_preserves_order_and_skips_missing() -> None:
    def get_tracks(track_ids: list[str]) -> list[Any]:
        assert track_ids == ["102", "100", "999"]
        return [make_track_raw("100", "Second"), make_track_raw("102", "First")]

    provider, _ = _provider(
        get_liked_tracks=[
            SimpleNamespace(id="102"),
            SimpleNamespace(id=100),
            SimpleNamespace(id="102"),
            SimpleNamespace(id=""),
            SimpleNamespace(id=True),
            None,
            SimpleNamespace(id="999"),
        ],
        get_tracks=get_tracks,
    )
    result = await provider.get_starred()
    assert [track.id for track in result] == ["zvuk:102", "zvuk:100"]
    assert [track.title for track in result] == ["First", "Second"]


async def test_get_starred_batches_liked_ids() -> None:
    liked = [SimpleNamespace(id=str(i)) for i in range(51)]
    batches: list[list[str]] = []

    def get_tracks(track_ids: list[str]) -> list[Any]:
        batches.append(track_ids)
        return [make_track_raw(track_id) for track_id in track_ids]

    provider, _ = _provider(get_liked_tracks=liked, get_tracks=get_tracks)
    result = await provider.get_starred()
    assert len(result) == 51
    assert batches == [[str(i) for i in range(50)], ["50"]]


async def test_get_starred_empty_list_skips_track_fetch() -> None:
    provider, fake = _provider(get_liked_tracks=[])
    assert await provider.get_starred() == []
    assert [call for call in fake.calls if call[0] != "init"] == [
        ("get_liked_tracks", (), {})
    ]

    none_provider, none_fake = _provider(get_liked_tracks=None)
    assert await none_provider.get_starred() == []
    assert [call for call in none_fake.calls if call[0] != "init"] == [
        ("get_liked_tracks", (), {})
    ]


async def test_get_starred_skips_missing_batch_and_propagates_errors() -> None:
    provider, _ = _provider(
        get_liked_tracks=[SimpleNamespace(id="100")],
        get_tracks=NotFoundError("missing"),
    )
    assert await provider.get_starred() == []

    unavailable, _ = _provider(get_liked_tracks=BotDetectedError("bot"))
    with pytest.raises(ZvukUnavailableError, match="418"):
        await unavailable.get_starred()

    api_error, _ = _provider(
        get_liked_tracks=[SimpleNamespace(id="100")],
        get_tracks=GraphQLError("broken"),
    )
    with pytest.raises(ZvukAPIError):
        await api_error.get_starred()


async def test_star_calls_like_track_with_raw_id() -> None:
    provider, fake = _provider(like_track=True)
    await provider.star("zvuk:100")
    await provider.star("100")
    await provider.star("zvuk:zvuk:100")
    await provider.star("   ")
    await provider.star("zvuk:")
    assert [call for call in fake.calls if call[0] != "init"] == [
        ("like_track", ("100",), {}),
        ("like_track", ("100",), {}),
        ("like_track", ("100",), {}),
    ]


async def test_unstar_calls_unlike_track_with_raw_id() -> None:
    provider, fake = _provider(unlike_track=True)
    await provider.unstar("zvuk:100")
    await provider.unstar("zvuk:")
    await provider.unstar("")
    assert [call for call in fake.calls if call[0] != "init"] == [
        ("unlike_track", ("100",), {})
    ]


async def test_star_unstar_false_return_is_idempotent_noop() -> None:
    provider, fake = _provider(like_track=False, unlike_track=False)
    await provider.star("zvuk:100")
    await provider.unstar("zvuk:100")
    assert [call for call in fake.calls if call[0] != "init"] == [
        ("like_track", ("100",), {}),
        ("unlike_track", ("100",), {}),
    ]


async def test_star_unstar_propagate_errors() -> None:
    api_error, _ = _provider(like_track=GraphQLError("broken"))
    with pytest.raises(ZvukAPIError):
        await api_error.star("zvuk:100")

    rate_limited, _ = _provider(unlike_track=RateLimitError("limited", retry_after=5))
    with pytest.raises(ZvukRateLimitError):
        await rate_limited.unstar("zvuk:100")


async def test_create_playlist_empty_reads_back_canonical_playlist() -> None:
    provider, fake = _provider(
        create_playlist="77",
        get_playlist=make_playlist_raw("77", "Fresh", tracks=[], duration=0),
        get_playlist_tracks=[],
    )

    playlist = await provider.create_playlist("Fresh")

    assert isinstance(playlist, Playlist)
    assert playlist.id == "zvuk:77"
    assert playlist.name == "Fresh"
    assert playlist.song_count == 0
    assert playlist.entries == []
    assert ("create_playlist", ("Fresh",), {"track_ids": []}) in fake.calls
    assert ("get_playlist", ("77",), {}) in fake.calls
    assert ("get_playlist_tracks", ("77",), {"limit": 50, "offset": 0}) in fake.calls


async def test_create_playlist_normalizes_song_ids_and_returns_entries() -> None:
    raw_ids = ["100", "101", "102", "103", "104", "105"]
    raw_tracks = [make_track_raw(track_id) for track_id in raw_ids]
    provider, fake = _provider(
        create_playlist="88",
        get_playlist=make_playlist_raw(
            "88",
            "Mix",
            tracks=[SimpleNamespace(id=track_id) for track_id in raw_ids],
            duration=1260,
        ),
        get_playlist_tracks=raw_tracks,
    )

    playlist = await provider.create_playlist(
        "Mix",
        song_ids=[
            "zvuk:100",
            "zvuk:song:101",
            "zvuk:track:102",
            "song:103",
            "track:104",
            "105",
        ],
    )

    assert playlist.id == "zvuk:88"
    assert [entry.id for entry in playlist.entries] == [
        f"zvuk:{track_id}" for track_id in raw_ids
    ]
    assert ("create_playlist", ("Mix",), {"track_ids": raw_ids}) in fake.calls


async def test_create_playlist_allows_duplicate_names() -> None:
    created_ids = iter(["90", "91"])

    def create(name: str, track_ids: list[str] | None = None) -> str:
        return next(created_ids)

    def get_playlist(playlist_id: str) -> Any:
        return make_playlist_raw(playlist_id, "Same Name", tracks=[], duration=0)

    provider, fake = _provider(
        create_playlist=create,
        get_playlist=get_playlist,
        get_playlist_tracks=[],
    )

    first = await provider.create_playlist("Same Name")
    second = await provider.create_playlist("Same Name")

    assert first.id == "zvuk:90"
    assert second.id == "zvuk:91"
    create_calls = [call for call in fake.calls if call[0] == "create_playlist"]
    assert [call[1] for call in create_calls] == [
        ("Same Name",),
        ("Same Name",),
    ]


async def test_update_playlist_adds_tracks_via_full_replacement() -> None:
    provider, fake = _provider(
        get_playlist_tracks=[make_track_raw("1"), make_track_raw("2")],
        update_playlist=True,
    )

    await provider.update_playlist("zvuk:30", song_ids=["zvuk:3", "zvuk:track:4"])

    assert (
        "update_playlist",
        ("30", ["1", "2", "3", "4"]),
        {"name": None},
    ) in fake.calls


async def test_update_playlist_removes_by_id_and_index() -> None:
    provider, fake = _provider(
        get_playlist_tracks=[make_track_raw(str(i)) for i in (1, 2, 3, 4)],
        update_playlist=True,
    )

    await provider.update_playlist(
        "zvuk:playlist:30",
        remove_song_ids=["zvuk:track:2"],
        remove_song_indexes=[3, 0],
    )

    assert ("update_playlist", ("30", ["3"]), {"name": None}) in fake.calls


async def test_update_playlist_non_member_removal_is_noop_full_replacement() -> None:
    provider, fake = _provider(
        get_playlist_tracks=[make_track_raw("1"), make_track_raw("2")],
        update_playlist=True,
    )

    await provider.update_playlist(
        "zvuk:30",
        remove_song_ids=["zvuk:999"],
        remove_song_indexes=[7],
    )

    assert ("update_playlist", ("30", ["1", "2"]), {"name": None}) in fake.calls


async def test_update_playlist_inserts_at_indexes_and_renames() -> None:
    provider, fake = _provider(
        get_playlist_tracks=[make_track_raw(str(i)) for i in (1, 2, 3)],
        update_playlist=True,
    )

    await provider.update_playlist(
        "zvuk:30",
        name="Renamed",
        song_ids=["zvuk:4", "zvuk:5"],
        song_indexes_to_add=[0, 2],
    )

    assert (
        "update_playlist",
        ("30", ["4", "1", "5", "2", "3"]),
        {"name": "Renamed"},
    ) in fake.calls


async def test_update_playlist_ignores_comment() -> None:
    provider, fake = _provider(
        get_playlist_tracks=[make_track_raw("1")],
        update_playlist=True,
    )

    await provider.update_playlist("zvuk:30", comment="Never stored")

    update_calls = [call for call in fake.calls if call[0] == "update_playlist"]
    assert update_calls == [("update_playlist", ("30", ["1"]), {"name": None})]


async def test_update_playlist_missing_maps_to_core_not_found() -> None:
    provider, _ = _provider(
        get_playlist_tracks=[],
        update_playlist=GraphQLError("Playlist not found"),
    )

    with pytest.raises(SubsonicError) as exc_info:
        await provider.update_playlist("zvuk:404", song_ids=["zvuk:1"])

    assert type(exc_info.value) is SubsonicError
    assert exc_info.value.code == 70
    assert exc_info.value.message == "Playlist not found"


async def test_delete_playlist_calls_zvuk_and_normalizes_id() -> None:
    provider, fake = _provider(delete_playlist=True)

    await provider.delete_playlist("zvuk:playlist:30")

    assert ("delete_playlist", ("30",), {}) in fake.calls


async def test_delete_playlist_missing_maps_to_core_not_found() -> None:
    provider, _ = _provider(
        delete_playlist=GraphQLError("Playlist not found"),
    )

    with pytest.raises(SubsonicError) as exc_info:
        await provider.delete_playlist("zvuk:404")

    assert type(exc_info.value) is SubsonicError
    assert exc_info.value.code == 70
    assert exc_info.value.message == "Playlist not found"


def _pool_track(release: Any) -> Any:
    return SimpleNamespace(release=release)


def _album_list_provider(
    releases: list[Any],
    *,
    playlist_ids: list[str] | None = None,
) -> tuple[ZvukProvider, FakeZvukClient]:
    pool_tracks = [_pool_track({"id": raw.id}) for raw in releases]
    return _provider(
        get_editorial_playlist_ids=playlist_ids or ["ed0"],
        get_playlist_tracks=pool_tracks,
        get_releases=releases,
    )


async def test_get_album_list_builds_editorial_pool_and_memoizes() -> None:
    playlist_ids = [f"ed{index}" for index in range(3)]

    def playlist_tracks(
        playlist_id: str, *, limit: int = 50, offset: int = 0
    ) -> list[Any]:
        index = int(playlist_id[2:])
        assert limit == 50
        assert offset == 0
        start = index * 47
        tracks = [_pool_track({"id": f"r{start + step:03d}"}) for step in range(48)]
        tracks.extend([_pool_track({}), _pool_track({"id": None})])
        return tracks

    release_batches: list[list[str]] = []

    def get_releases(release_ids: list[str]) -> list[Any]:
        release_batches.append(list(release_ids))
        return [
            make_release_raw(release_id, f"Album {release_id}")
            for release_id in release_ids
        ]

    provider, fake = _provider(
        get_editorial_playlist_ids=playlist_ids,
        get_playlist_tracks=playlist_tracks,
        get_releases=get_releases,
    )
    albums = await provider.get_album_list("alphabeticalByName", size=500, offset=0)

    assert len(albums) == 120
    assert [album.id for album in albums] == [
        f"zvuk:r{index:03d}" for index in range(120)
    ]
    assert [len(batch) for batch in release_batches] == [50, 50, 20]
    assert release_batches[0][0] == "r000"
    assert release_batches[-1][-1] == "r119"
    playlist_calls = [call for call in fake.calls if call[0] == "get_playlist_tracks"]
    assert [call[1] for call in playlist_calls] == [
        ("ed0",),
        ("ed1",),
        ("ed2",),
    ]
    assert [call[2] for call in playlist_calls] == [{"limit": 50, "offset": 0}] * 3

    calls_before = len(fake.calls)
    again = await provider.get_album_list("alphabeticalByName", size=500, offset=0)
    assert [album.id for album in again] == [album.id for album in albums]
    assert len(fake.calls) == calls_before


async def test_get_album_list_orders_each_list_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    releases = [
        make_release_raw(
            "r1", "beta", date="2021-01-01", artists=[make_artist_raw("1", "Zed")]
        ),
        make_release_raw(
            "r2", "Alpha", date="2023-01-01", artists=[make_artist_raw("2", "zed")]
        ),
        make_release_raw(
            "r3", "gamma", date="2020-01-01", artists=[make_artist_raw("3", "alpha")]
        ),
        make_release_raw(
            "r4", "Delta", date="2023-01-01", artists=[make_artist_raw("4", "ALPHA")]
        ),
        make_release_raw("r5", "Echo", date="", artists=[]),
    ]
    provider, _ = _album_list_provider(releases)
    expected_years = ["zvuk:r2", "zvuk:r4", "zvuk:r1", "zvuk:r3", "zvuk:r5"]

    for list_type in ("newest", "recent", "byYear"):
        albums = await provider.get_album_list(list_type, size=10)
        assert [album.id for album in albums] == expected_years

    by_name = await provider.get_album_list("alphabeticalByName", size=10)
    assert [album.id for album in by_name] == [
        "zvuk:r2",
        "zvuk:r1",
        "zvuk:r4",
        "zvuk:r5",
        "zvuk:r3",
    ]
    by_artist = await provider.get_album_list("alphabeticalByArtist", size=10)
    assert [album.id for album in by_artist] == [
        "zvuk:r5",
        "zvuk:r3",
        "zvuk:r4",
        "zvuk:r1",
        "zvuk:r2",
    ]

    def reverse_shuffle(items: list[Album]) -> None:
        items.reverse()

    monkeypatch.setattr("random.shuffle", reverse_shuffle)
    shuffled = await provider.get_album_list("random", size=10)
    assert [album.id for album in shuffled] == [
        "zvuk:r5",
        "zvuk:r4",
        "zvuk:r3",
        "zvuk:r2",
        "zvuk:r1",
    ]
    assert sorted(album.id for album in shuffled) == sorted(
        album.id for album in by_name
    )
    after = await provider.get_album_list("newest", size=10)
    assert [album.id for album in after] == expected_years


async def test_get_album_list_slices_and_handles_unknown_types() -> None:
    releases = [make_release_raw(f"r{index}", f"Album {index}") for index in range(5)]
    provider, _ = _album_list_provider(releases)

    page = await provider.get_album_list("alphabeticalByName", size=2, offset=1)
    assert [album.id for album in page] == ["zvuk:r1", "zvuk:r2"]
    assert await provider.get_album_list("alphabeticalByName", size=0) == []
    all_albums = await provider.get_album_list("alphabeticalByName", size=500)
    assert len(all_albums) == 5
    assert await provider.get_album_list("alphabeticalByName", offset=10) == []

    for list_type in ("starred", "byGenre", "recentlyPlayed", "unknown"):
        assert await provider.get_album_list(list_type) == []


async def test_get_album_list_skips_failed_playlist_without_memoizing() -> None:
    state = {"fail": True}

    def playlist_tracks(
        playlist_id: str, *, limit: int = 50, offset: int = 0
    ) -> list[Any]:
        if playlist_id == "ed1":
            if state["fail"]:
                raise GraphQLError("broken playlist")
            return [_pool_track({"id": "r2"})]
        return [_pool_track({"id": "r1"})]

    def get_releases(release_ids: list[str]) -> list[Any]:
        return [
            make_release_raw(release_id, f"Album {release_id}")
            for release_id in release_ids
        ]

    provider, fake = _provider(
        get_editorial_playlist_ids=["ed1", "ed2"],
        get_playlist_tracks=playlist_tracks,
        get_releases=get_releases,
    )
    partial = await provider.get_album_list("alphabeticalByName", size=10)
    assert [album.id for album in partial] == ["zvuk:r1"]
    assert provider._memo_get("editorial:albums") is None

    state["fail"] = False
    full = await provider.get_album_list("alphabeticalByName", size=10)
    assert [album.id for album in full] == ["zvuk:r1", "zvuk:r2"]
    assert provider._memo_get("editorial:albums") is not None

    calls_before = len(fake.calls)
    cached = await provider.get_album_list("alphabeticalByName", size=10)
    assert [album.id for album in cached] == ["zvuk:r1", "zvuk:r2"]
    assert len(fake.calls) == calls_before


async def test_get_album_list_skips_failed_release_chunk_without_memoizing() -> None:
    release_ids = [f"r{index:03d}" for index in range(51)]
    state = {"fail": True}

    def get_releases(batch: list[str]) -> list[Any]:
        if state["fail"] and len(batch) == 50:
            raise NotFoundError("missing chunk")
        return [
            make_release_raw(release_id, f"Album {release_id}") for release_id in batch
        ]

    provider, fake = _provider(
        get_editorial_playlist_ids=["ed0"],
        get_playlist_tracks=[_pool_track({"id": rid}) for rid in release_ids],
        get_releases=get_releases,
    )
    partial = await provider.get_album_list("alphabeticalByName", size=500)
    assert [album.id for album in partial] == ["zvuk:r050"]
    assert provider._memo_get("editorial:albums") is None

    state["fail"] = False
    full = await provider.get_album_list("alphabeticalByName", size=500)
    assert len(full) == 51
    assert provider._memo_get("editorial:albums") is not None

    calls_before = len(fake.calls)
    cached = await provider.get_album_list("alphabeticalByName", size=500)
    assert len(cached) == 51
    assert len(fake.calls) == calls_before


def _similar_track(
    track_id: str,
    title: str = "",
    *,
    artist_id: str = "20",
    artist_name: str = "Artist One",
    release_id: str = "10",
    release_title: str = "Album One",
) -> Any:
    artist = make_artist_raw(artist_id, artist_name)
    release = make_release_raw(release_id, release_title, artists=[artist])
    return make_track_raw(
        track_id,
        title or f"Song {track_id}",
        artists=[artist],
        release=release,
    )


def _seed_track(
    track_id: str = "100",
    *,
    release_id: str | None = "10",
    artist_id: str = "20",
    artist_name: str = "Artist One",
) -> Any:
    artist = make_artist_raw(artist_id, artist_name)
    release = (
        make_release_raw(release_id, "Seed Album", artists=[artist])
        if release_id is not None
        else None
    )
    return SimpleNamespace(
        id=track_id,
        title="Seed Track",
        duration=200,
        explicit=False,
        artists=[artist],
        release=release,
        position=1,
        genres=[SimpleNamespace(name="Rock")],
        has_flac=True,
    )


async def test_similar_songs_artist_uses_related_artist_and_synthesis() -> None:
    artist_one = make_artist_raw(
        "20",
        "Artist One",
        related_artists=[
            make_artist_raw("20", "Artist One"),
            make_artist_raw("21", "Artist Two"),
        ],
    )
    provider, fake = _provider(
        get_artists=[artist_one],
        synthesis_playlist_build=SimpleNamespace(id="syn-1"),
        get_playlist_tracks=[
            _similar_track("200", "Model Track"),
            _similar_track("200", "Duplicate"),
            {
                "id": "201",
                "title": "Dict Track",
                "duration": 180,
                "explicit": False,
                "artists": [{"id": "21", "title": "Artist Two"}],
                "release": {
                    "id": "r20",
                    "title": "Dict Album",
                    "date": "2021-02-03",
                    "image": {"src": "/static/dict.jpg"},
                    "artists": [{"id": "21", "title": "Artist Two"}],
                },
            },
            {"id": "", "title": "No Id"},
            {
                "id": "202",
                "title": "   ",
                "artists": [{"id": "20", "title": "Artist One"}],
            },
            _similar_track("203", "Last"),
        ],
    )

    tracks = await provider.get_similar_songs("artist:20", count=3)

    assert [track.id for track in tracks] == [
        "zvuk:200",
        "zvuk:201",
        "zvuk:203",
    ]
    assert all(track.provider == "zvuk" for track in tracks)
    assert tracks[0].title == "Model Track"
    assert tracks[0].artist == "Artist One"
    assert tracks[0].artist_id == "20"
    assert tracks[0].album == "Album One"
    assert tracks[0].album_id == "10"
    dict_track = tracks[1]
    assert dict_track.title == "Dict Track"
    assert dict_track.artist == "Artist Two"
    assert dict_track.artist_id == "21"
    assert dict_track.album == "Dict Album"
    assert dict_track.album_id == "r20"
    assert dict_track.year == 2021
    assert dict_track.cover_url == "zvuk:cover:/static/dict.jpg"

    assert [call for call in fake.calls if call[0] != "init"] == [
        (
            "get_artists",
            (["20"],),
            {"with_releases": True, "with_related_artists": True},
        ),
        ("synthesis_playlist_build", ("20", "21"), {}),
        ("get_playlist_tracks", ("syn-1",), {"limit": 3, "offset": 0}),
    ]


async def test_similar_songs_artist_falls_back_to_artist_search() -> None:
    provider, fake = _provider(
        get_artists=[
            make_artist_raw(
                "20",
                "Artist One",
                related_artists=[make_artist_raw("20", "Artist One")],
            )
        ],
        search=make_search(
            artists=[
                make_artist_raw("20", "Artist One"),
                make_artist_raw("22", "Artist Two"),
            ]
        ),
        synthesis_playlist_build=SimpleNamespace(id="syn-2"),
        get_playlist_tracks=[_similar_track("300", artist_id="22")],
    )

    tracks = await provider.get_similar_songs("artist:20", count=5)

    assert [track.id for track in tracks] == ["zvuk:300"]
    calls = [call for call in fake.calls if call[0] != "init"]
    assert [call[0] for call in calls] == [
        "get_artists",
        "search",
        "synthesis_playlist_build",
        "get_playlist_tracks",
    ]
    assert calls[1][1] == ("Artist One",)
    assert calls[1][2]["limit"] == 10
    assert calls[1][2]["tracks"] is False
    assert calls[1][2]["artists"] is True
    assert calls[1][2]["releases"] is False
    assert calls[2][1] == ("20", "22")
    assert calls[3][1] == ("syn-2",)
    assert calls[3][2] == {"limit": 5, "offset": 0}


async def test_similar_songs_artist_without_second_artist_returns_empty() -> None:
    provider, fake = _provider(
        get_artists=[make_artist_raw("20", "Artist One")],
        search=make_search(artists=[]),
    )

    assert await provider.get_similar_songs("artist:20") == []
    calls_after_first = len(fake.calls)
    assert await provider.get_similar_songs("artist:20") == []
    assert len(fake.calls) == calls_after_first
    assert [call[0] for call in fake.calls if call[0] != "init"] == [
        "get_artists",
        "search",
    ]


async def test_similar_songs_artist_missing_info_returns_empty() -> None:
    provider, fake = _provider(get_artists=[])

    assert await provider.get_similar_songs("artist:20") == []
    assert [call[0] for call in fake.calls if call[0] != "init"] == ["get_artists"]


async def test_similar_songs_artist_lookup_errors_degrade_to_empty() -> None:
    provider, fake = _provider(
        get_artists=GraphQLError("artists failed"),
        search=make_search(artists=[make_artist_raw("21", "Artist Two")]),
        synthesis_playlist_build=SimpleNamespace(id="syn"),
        get_playlist_tracks=[],
    )

    assert await provider.get_similar_songs("artist:20") == []
    assert [call[0] for call in fake.calls if call[0] != "init"] == ["get_artists"]
    assert provider._memo_get("similar-artist:20") is None

    search_provider, search_fake = _provider(
        get_artists=[make_artist_raw("20", "Artist One")],
        search=GraphQLError("search failed"),
        synthesis_playlist_build=SimpleNamespace(id="syn"),
    )
    assert await search_provider.get_similar_songs("artist:20") == []
    assert [call[0] for call in search_fake.calls if call[0] != "init"] == [
        "get_artists",
        "search",
    ]
    assert search_provider._memo_get("similar-artist:20") is None


async def test_similar_songs_album_adds_synthesis_top_up_and_caps() -> None:
    artist_one = make_artist_raw("20", "Artist One")
    album = make_release_raw(
        "10",
        "Seed Album",
        artists=[artist_one],
        tracks=[
            make_simple_track("100", "Own One", artists=[artist_one]),
            make_simple_track("101", "Own Two", artists=[artist_one]),
        ],
    )
    related = make_artist_raw(
        "20",
        "Artist One",
        related_artists=[make_artist_raw("21", "Artist Two")],
    )
    provider, fake = _provider(
        get_release=album,
        get_artists=[related],
        synthesis_playlist_build=SimpleNamespace(id="syn-3"),
        get_playlist_tracks=[
            _similar_track("100", "Duplicate Seed"),
            _similar_track("102", artist_id="21"),
            _similar_track("103", artist_id="21"),
            _similar_track("104", artist_id="21"),
        ],
    )

    tracks = await provider.get_similar_songs("album:10", count=4)

    assert [track.id for track in tracks] == [
        "zvuk:100",
        "zvuk:101",
        "zvuk:102",
        "zvuk:103",
    ]
    assert tracks[0].album == "Seed Album"
    assert tracks[1].title == "Own Two"
    assert [call for call in fake.calls if call[0] != "init"] == [
        ("get_release", ("10",), {}),
        (
            "get_artists",
            (["20"],),
            {"with_releases": True, "with_related_artists": True},
        ),
        ("synthesis_playlist_build", ("20", "21"), {}),
        ("get_playlist_tracks", ("syn-3",), {"limit": 4, "offset": 0}),
    ]


async def test_similar_songs_album_short_circuits_when_own_tracks_fill_count() -> None:
    artist_one = make_artist_raw("20", "Artist One")
    album = make_release_raw(
        "10",
        "Seed Album",
        artists=[artist_one],
        tracks=[
            make_simple_track("100", "Own One", artists=[artist_one]),
            make_simple_track("101", "Own Two", artists=[artist_one]),
        ],
    )
    provider, fake = _provider(
        get_release=album,
        get_artists=[make_artist_raw("20", "Artist One")],
        synthesis_playlist_build=SimpleNamespace(id="syn"),
    )

    tracks = await provider.get_similar_songs("album:10", count=2)

    assert [track.id for track in tracks] == ["zvuk:100", "zvuk:101"]
    assert [call[0] for call in fake.calls if call[0] != "init"] == ["get_release"]


async def test_similar_songs_album_returns_own_tracks_without_second_artist() -> None:
    artist_one = make_artist_raw("20", "Artist One")
    album = make_release_raw(
        "10",
        "Seed Album",
        artists=[artist_one],
        tracks=[make_simple_track("100", "Own One", artists=[artist_one])],
    )
    provider, fake = _provider(
        get_release=album,
        get_artists=[make_artist_raw("20", "Artist One")],
        search=make_search(artists=[]),
    )

    tracks = await provider.get_similar_songs("album:10", count=5)

    assert [track.id for track in tracks] == ["zvuk:100"]
    assert [call[0] for call in fake.calls if call[0] != "init"] == [
        "get_release",
        "get_artists",
        "search",
    ]


async def test_similar_songs_album_survives_artist_lookup_failure() -> None:
    artist_one = make_artist_raw("20", "Artist One")
    album = make_release_raw(
        "10",
        "Seed Album",
        artists=[artist_one],
        tracks=[make_simple_track("100", "Own One", artists=[artist_one])],
    )
    provider, fake = _provider(
        get_release=album,
        get_artists=GraphQLError("artists failed"),
    )

    tracks = await provider.get_similar_songs("album:10", count=5)

    assert [track.id for track in tracks] == ["zvuk:100"]
    assert [call[0] for call in fake.calls if call[0] != "init"] == [
        "get_release",
        "get_artists",
    ]


async def test_similar_songs_album_lookup_failure_returns_empty() -> None:
    provider, fake = _provider(get_release=GraphQLError("release failed"))

    assert await provider.get_similar_songs("album:10") == []
    assert [call[0] for call in fake.calls if call[0] != "init"] == ["get_release"]


async def test_similar_songs_track_uses_album_and_excludes_seed() -> None:
    artist_one = make_artist_raw("20", "Artist One")
    album = make_release_raw(
        "10",
        "Seed Album",
        artists=[artist_one],
        tracks=[
            make_simple_track("100", "Seed Track", artists=[artist_one]),
            make_simple_track("101", "Own Neighbor", artists=[artist_one]),
        ],
    )
    provider, fake = _provider(
        get_track=_seed_track("100"),
        get_release=album,
        get_artists=[
            make_artist_raw(
                "20",
                "Artist One",
                related_artists=[make_artist_raw("21", "Artist Two")],
            )
        ],
        synthesis_playlist_build=SimpleNamespace(id="syn-4"),
        get_playlist_tracks=[
            _similar_track("100"),
            _similar_track("101"),
            _similar_track("102", artist_id="21"),
            _similar_track("103", artist_id="21"),
        ],
    )

    tracks = await provider.get_similar_songs("track:100", count=3)

    assert [track.id for track in tracks] == [
        "zvuk:101",
        "zvuk:102",
        "zvuk:103",
    ]
    assert [call[0] for call in fake.calls if call[0] != "init"] == [
        "get_track",
        "get_release",
        "get_artists",
        "synthesis_playlist_build",
        "get_playlist_tracks",
    ]


async def test_similar_songs_song_alias_uses_artist_path_without_album() -> None:
    provider, fake = _provider(
        get_track=_seed_track("100", release_id=None),
        get_artists=[
            make_artist_raw(
                "20",
                "Artist One",
                related_artists=[make_artist_raw("21", "Artist Two")],
            )
        ],
        synthesis_playlist_build=SimpleNamespace(id="syn-5"),
        get_playlist_tracks=[_similar_track("200", artist_id="21")],
    )

    tracks = await provider.get_similar_songs("zvuk:song:100", count=5)

    assert [track.id for track in tracks] == ["zvuk:200"]
    assert [call[0] for call in fake.calls if call[0] != "init"] == [
        "get_track",
        "get_artists",
        "synthesis_playlist_build",
        "get_playlist_tracks",
    ]


async def test_similar_songs_track_falls_back_to_artist_when_album_fails() -> None:
    provider, fake = _provider(
        get_track=_seed_track("100"),
        get_release=NotFoundError("missing album"),
        get_artists=[
            make_artist_raw(
                "20",
                "Artist One",
                related_artists=[make_artist_raw("21", "Artist Two")],
            )
        ],
        synthesis_playlist_build=SimpleNamespace(id="syn-6"),
        get_playlist_tracks=[
            _similar_track("100"),
            _similar_track("201", artist_id="21"),
        ],
    )

    tracks = await provider.get_similar_songs("track:100", count=5)

    assert [track.id for track in tracks] == ["zvuk:201"]
    assert [call[0] for call in fake.calls if call[0] != "init"] == [
        "get_track",
        "get_release",
        "get_artists",
        "synthesis_playlist_build",
        "get_playlist_tracks",
    ]


async def test_similar_songs_track_missing_returns_empty() -> None:
    provider, fake = _provider(get_track=NotFoundError("missing"))

    assert await provider.get_similar_songs("track:404") == []
    assert [call[0] for call in fake.calls if call[0] != "init"] == ["get_track"]

    none_provider, none_fake = _provider(get_track=None)
    assert await none_provider.get_similar_songs("track:404") == []
    assert [call[0] for call in none_fake.calls if call[0] != "init"] == ["get_track"]


@pytest.mark.parametrize(
    ("item_id", "count"),
    [
        ("", 10),
        ("   ", 10),
        ("zvuk:", 10),
        ("nonsense", 10),
        ("playlist:30", 10),
        ("track:", 10),
        ("artist:   ", 10),
        (":1", 10),
        ("zvuk:track:", 10),
        ("artist:20", 0),
        ("album:10", -1),
        ("song:100", 0),
    ],
)
async def test_similar_songs_rejects_unknown_ids_and_non_positive_count(
    item_id: str, count: int
) -> None:
    provider, fake = _provider(
        get_artists=[make_artist_raw("20")],
        synthesis_playlist_build=SimpleNamespace(id="syn"),
    )

    assert await provider.get_similar_songs(item_id, count=count) == []
    assert fake.calls == []


async def test_similar_songs_synthesis_failures_degrade() -> None:
    artist = make_artist_raw(
        "20",
        "Artist One",
        related_artists=[make_artist_raw("21", "Artist Two")],
    )

    build_fail, build_fake = _provider(
        get_artists=[artist],
        synthesis_playlist_build=GraphQLError("build failed"),
    )
    assert await build_fail.get_similar_songs("artist:20") == []
    assert [call[0] for call in build_fake.calls if call[0] != "init"] == [
        "get_artists",
        "synthesis_playlist_build",
    ]

    empty_build, empty_fake = _provider(
        get_artists=[artist],
        synthesis_playlist_build=None,
    )
    assert await empty_build.get_similar_songs("artist:20") == []
    assert [call[0] for call in empty_fake.calls if call[0] != "init"] == [
        "get_artists",
        "synthesis_playlist_build",
    ]

    tracks_fail, tracks_fake = _provider(
        get_artists=[artist],
        synthesis_playlist_build=SimpleNamespace(id="syn-7", tracks=[]),
        get_playlist_tracks=GraphQLError("tracks failed"),
    )
    assert await tracks_fail.get_similar_songs("artist:20") == []
    assert tracks_fail._memo_get("synthesis:20:21") is None
    assert [call[0] for call in tracks_fake.calls if call[0] != "init"] == [
        "get_artists",
        "synthesis_playlist_build",
        "get_playlist_tracks",
    ]

    inline, inline_fake = _provider(
        get_artists=[artist],
        synthesis_playlist_build=SimpleNamespace(
            id="syn-8",
            tracks=[_similar_track("220")],
        ),
        get_playlist_tracks=NotFoundError("missing playlist"),
    )
    inline_tracks = await inline.get_similar_songs("artist:20")
    assert [track.id for track in inline_tracks] == ["zvuk:220"]
    assert inline._memo_get("synthesis:20:21") is not None
    assert [call[0] for call in inline_fake.calls if call[0] != "init"] == [
        "get_artists",
        "synthesis_playlist_build",
        "get_playlist_tracks",
    ]


async def test_similar_songs_memoizes_and_never_deletes_synthesis_playlist() -> None:
    artist = make_artist_raw(
        "20",
        "Artist One",
        related_artists=[make_artist_raw("21", "Artist Two")],
    )
    provider, fake = _provider(
        get_artists=[artist],
        synthesis_playlist_build=SimpleNamespace(id="syn-9"),
        get_playlist_tracks=[
            _similar_track("200"),
            _similar_track("201"),
            _similar_track("202"),
        ],
    )

    first = await provider.get_similar_songs("artist:20", count=3)

    assert [track.id for track in first] == ["zvuk:200", "zvuk:201", "zvuk:202"]
    assert provider._memo_get("similar-artist:20") == "21"
    cached = provider._memo_get("synthesis:20:21")
    assert isinstance(cached, tuple)
    assert cached[0] == 3
    calls_after_first = len(fake.calls)
    assert calls_after_first == 4

    second = await provider.get_similar_songs("artist:20", count=2)

    assert [track.id for track in second] == ["zvuk:200", "zvuk:201"]
    assert len(fake.calls) == calls_after_first
    assert not any(
        call[0] in {"create_playlist", "update_playlist", "delete_playlist"}
        for call in fake.calls
    )

    third = await provider.get_similar_songs("artist:20", count=4)

    assert [track.id for track in third] == ["zvuk:200", "zvuk:201", "zvuk:202"]
    new_calls = fake.calls[calls_after_first:]
    assert [call[0] for call in new_calls] == [
        "synthesis_playlist_build",
        "get_playlist_tracks",
    ]
    assert new_calls[1][2] == {"limit": 4, "offset": 0}
