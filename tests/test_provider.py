"""Unit tests for ZvukProvider mapping, search, streams, and features."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from subshim.core.models import Artist, Lyrics, Playlist, Quality, Track
from subshim.core.provider import CAPABILITY_METHOD_MAP, ProviderFeature
from zvuk_music.exceptions import BotDetectedError, NotFoundError

from subshim_provider_zvuk.api import (
    ZvukAPIError,
    ZvukConfigError,
    ZvukUnavailableError,
)
from subshim_provider_zvuk.provider import ZvukProvider
from tests.helpers import (
    FakeZvukClient,
    make_artist_raw,
    make_playlist_raw,
    make_release_raw,
    make_search,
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
    assert first.album_id == "zvuk:10"
    assert first.artist_id == "zvuk:20"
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


async def test_search_page_honors_independent_offsets_and_counts() -> None:
    track_items = [make_track_raw(str(i), f"T{i}") for i in range(10)]
    artist_items = [make_artist_raw(str(i), f"A{i}") for i in range(10)]
    release_items = [make_release_raw(str(i), f"R{i}") for i in range(10)]

    def search(
        query: str,
        *,
        limit: int = 20,
        tracks: bool = True,
        artists: bool = True,
        releases: bool = True,
        **kwargs: Any,
    ) -> Any:
        return make_search(
            tracks=track_items if tracks else None,
            artists=artist_items if artists else None,
            releases=release_items if releases else None,
        )

    provider, fake = _provider(search=search)
    result = await provider.search_page(
        "q",
        song_count=2,
        song_offset=3,
        artist_count=0,
        artist_offset=9,
        album_count=1,
        album_offset=4,
    )
    assert [t.title for t in result.tracks] == ["T3", "T4"]
    assert result.artists == []
    assert [a.title for a in result.albums] == ["R4"]
    assert [call[0] for call in fake.calls].count("search") == 2
    track_call, release_call = fake.calls[1], fake.calls[2]
    assert track_call[2]["limit"] == 5
    assert track_call[2]["tracks"] is True
    assert track_call[2]["artists"] is False
    assert release_call[2]["limit"] == 5
    assert release_call[2]["releases"] is True
    assert release_call[2]["tracks"] is False


async def test_search_page_negative_offset_clamps_and_zero_counts_skip() -> None:
    track_items = [make_track_raw(str(i), f"T{i}") for i in range(5)]
    provider, fake = _provider(
        search=lambda *_args, **_kwargs: make_search(tracks=track_items)
    )
    result = await provider.search_page(
        "q",
        song_count=2,
        song_offset=-4,
        artist_count=0,
        album_count=0,
    )
    assert [t.title for t in result.tracks] == ["T0", "T1"]
    assert fake.calls[1][2]["limit"] == 2
    assert len(fake.calls) == 2

    provider2, fake2 = _provider(search=make_search(tracks=[]))
    empty = await provider2.search_page(
        "q", song_count=0, artist_count=0, album_count=0
    )
    assert empty.tracks == []
    assert empty.artists == []
    assert empty.albums == []
    assert fake2.calls == []


async def test_get_track_strips_prefix_and_handles_not_found() -> None:
    provider, fake = _provider(get_track=make_track_raw("100", "Song One"))
    track = await provider.get_track("zvuk:100")
    assert track is not None
    assert track.id == "zvuk:100"
    assert fake.calls[1] == ("get_track", ("100",), {})

    assert await provider.get_track("") is None
    assert await provider.get_track("zvuk:") is None
    assert fake.call_names().count("get_track") == 1

    missing, _ = _provider(get_track=NotFoundError("missing"))
    assert await missing.get_track("zvuk:404") is None
    none_provider, _ = _provider(get_track=None)
    assert await none_provider.get_track("zvuk:404") is None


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
    assert album.tracks[0].album_id == "zvuk:10"
    assert album.tracks[0].cover_url == "zvuk:cover:/static/album.jpg"
    assert fake.calls[1] == ("get_release", ("10",), {})

    assert await provider.get_album("") is None
    missing, _ = _provider(get_release=NotFoundError("missing"))
    assert await missing.get_album("zvuk:404") is None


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
    assert [t.id for t in album.tracks] == ["zvuk:101", "zvuk:102"]
    assert fake.calls[1] == (
        "get_artists",
        (["20"],),
        {"with_releases": True},
    )
    assert fake.calls[2] == ("get_releases", (["10"],), {})

    assert await provider.get_artist("") is None
    empty, fake_empty = _provider(get_artists=[])
    assert await empty.get_artist("zvuk:404") is None
    assert fake_empty.call_names().count("get_releases") == 0
    missing, _ = _provider(get_artists=NotFoundError("missing"))
    assert await missing.get_artist("zvuk:404") is None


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
    assert fake.calls[2] == ("get_playlists", (["30", "31"],), {})
    assert playlists[1].cover_url is None

    empty, fake_empty = _provider(get_user_playlists=[])
    assert await empty.get_playlists() == []
    assert fake_empty.call_names().count("get_playlists") == 0
    missing, _ = _provider(get_user_playlists=NotFoundError("missing"))
    assert await missing.get_playlists() == []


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
    assert playlist.entries[-1].title == "Song 52"
    track_calls = [call for call in fake.calls if call[0] == "get_playlist_tracks"]
    assert [call[2]["offset"] for call in track_calls] == [0, 50]
    assert all(call[2]["limit"] == 50 for call in track_calls)

    assert await provider.get_playlist("") is None
    missing, _ = _provider(get_playlist=NotFoundError("missing"))
    assert await missing.get_playlist("zvuk:404") is None
    none_provider, _ = _provider(get_playlist=None)
    assert await none_provider.get_playlist("zvuk:404") is None


async def test_get_all_artists_builds_hierarchy() -> None:
    release = make_release_raw(
        "10",
        "Album One",
        tracks=[
            make_simple_track("101", "First"),
            make_simple_track("102", "Second"),
        ],
    )
    artist_one = make_artist_raw(
        "20", "Artist One", releases=[SimpleNamespace(id="10")]
    )
    artist_two = make_artist_raw("21", "Artist Two", releases=[])
    provider, fake = _provider(
        get_collection=SimpleNamespace(
            artists=[
                SimpleNamespace(id="20"),
                SimpleNamespace(id="21"),
                SimpleNamespace(id="20"),
            ]
        ),
        get_artists=[artist_one, artist_two],
        get_releases=[release],
    )
    artists = await provider.get_all_artists()
    assert [a.id for a in artists] == ["zvuk:20", "zvuk:21"]
    assert artists[0].name == "Artist One"
    assert artists[0].album_count == 1
    assert artists[0].track_count == 2
    assert len(artists[0].albums) == 1
    assert artists[0].albums[0].tracks[0].title == "First"
    assert artists[1].albums == []
    assert fake.calls[2] == (
        "get_artists",
        (["20", "21"],),
        {"with_releases": True},
    )
    assert fake.calls[3] == ("get_releases", (["10"],), {})


async def test_get_all_artists_empty_collection() -> None:
    provider, fake = _provider(get_collection=None)
    assert await provider.get_all_artists() == []
    assert fake.call_names() == ["init", "get_collection"]

    empty, fake_empty = _provider(get_collection=SimpleNamespace(artists=[]))
    assert await empty.get_all_artists() == []
    assert fake_empty.call_names().count("get_artists") == 0

    missing, _ = _provider(get_collection=NotFoundError("missing"))
    assert await missing.get_all_artists() == []


async def test_get_starred_hydrates_ids_in_liked_order() -> None:
    provider, fake = _provider(
        get_liked_tracks=[
            SimpleNamespace(id="102"),
            SimpleNamespace(id="101"),
        ],
        get_tracks=[
            make_track_raw("101", "One"),
            make_track_raw("102", "Two"),
        ],
    )
    tracks = await provider.get_starred()
    assert [t.id for t in tracks] == ["zvuk:102", "zvuk:101"]
    assert [t.title for t in tracks] == ["Two", "One"]
    assert fake.calls[2] == (
        "get_tracks",
        (["102", "101"],),
        {},
    )

    empty, fake_empty = _provider(get_liked_tracks=[])
    assert await empty.get_starred() == []
    assert fake_empty.call_names().count("get_tracks") == 0
    missing, _ = _provider(get_liked_tracks=NotFoundError("missing"))
    assert await missing.get_starred() == []


async def test_star_and_unstar_call_library_mutations() -> None:
    provider, fake = _provider(like_track=True, unlike_track=True)
    await provider.star("zvuk:100")
    await provider.unstar("zvuk:100")
    assert fake.calls[1] == ("like_track", ("100",), {})
    assert fake.calls[2] == ("unlike_track", ("100",), {})

    await provider.star("")
    await provider.unstar("")
    assert len(fake.calls) == 3

    rejected, _ = _provider(like_track=False, unlike_track=False)
    with pytest.raises(ZvukAPIError):
        await rejected.star("zvuk:100")
    with pytest.raises(ZvukAPIError):
        await rejected.unstar("zvuk:100")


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
