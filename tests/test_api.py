"""Tests for ZvukAPI configuration, errors, cooldowns, media, and headers."""

from __future__ import annotations

import base64
import logging
import time
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from subshim.core.models import Quality
from zvuk_music.exceptions import (
    BadRequestError,
    BotDetectedError,
    GraphQLError,
    NetworkError,
    NotFoundError,
    RateLimitError,
    TimedOutError,
    UnauthorizedError,
)

import subshim_provider_zvuk.api as api_module
from subshim_provider_zvuk.api import (
    SearchKind,
    ZvukAPI,
    ZvukAPIError,
    ZvukAuthError,
    ZvukConfigError,
    ZvukNotFoundError,
    ZvukRateLimitError,
    ZvukUnavailableError,
    resolve_quality,
    resolve_token,
)
from subshim_provider_zvuk.provider import ZvukProvider
from tests.helpers import (
    FakeZvukClient,
    make_artist_raw,
    make_release_raw,
    make_raw_search_item,
    make_search,
    make_stream,
    make_track_raw,
)


def _http_client(handler: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


_LEGACY_COVER_URL = (
    "https://cdn-image.zvuk.com/pic?hash=abc123&size={size}&type=release"
)
_CONCRETE_COVER_URL = _LEGACY_COVER_URL.replace("{size}", "1000x1000")


def _legacy_cover_id(src: str = _LEGACY_COVER_URL) -> str:
    encoded = base64.b64encode(src.encode("utf-8")).decode("ascii")
    return f"zvuk:cover:{encoded}"


def test_resolve_token_prefers_config_then_extra_then_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SUBSHIM_ZVUK_TOKEN", "env-token")
    assert resolve_token({"token": " cfg-token "}) == "cfg-token"
    assert resolve_token({"extra": {"token": "extra-token"}}) == "extra-token"
    assert resolve_token({}) == "env-token"
    monkeypatch.delenv("SUBSHIM_ZVUK_TOKEN")
    assert resolve_token({}) is None
    assert resolve_token({"token": "   "}) is None


def test_resolve_quality_defaults_and_aliases() -> None:
    assert resolve_quality({}) == Quality.HIGH
    assert resolve_quality({"quality": "high"}) == Quality.HIGH
    assert resolve_quality({"quality": "mid"}) == Quality.MEDIUM
    assert resolve_quality({"quality": "flac"}) == Quality.LOSSLESS
    assert resolve_quality({"extra": {"quality": "lossless"}}) == Quality.LOSSLESS
    assert resolve_quality({"quality": Quality.MEDIUM}) == Quality.MEDIUM


def test_resolve_quality_rejects_unknown_value() -> None:
    with pytest.raises(ZvukConfigError):
        resolve_quality({"quality": "ultra"})


def test_resolve_quality_env_fallback_and_precedence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SUBSHIM_ZVUK_QUALITY", "lossless")
    assert resolve_quality({}) == Quality.LOSSLESS
    assert resolve_quality({"extra": {"quality": "mid"}}) == Quality.MEDIUM
    assert resolve_quality({"quality": "high"}) == Quality.HIGH
    monkeypatch.setenv("SUBSHIM_ZVUK_QUALITY", "flac")
    assert resolve_quality({}) == Quality.LOSSLESS
    monkeypatch.setenv("SUBSHIM_ZVUK_QUALITY", "")
    assert resolve_quality({}) == Quality.HIGH
    monkeypatch.setenv("SUBSHIM_ZVUK_QUALITY", "ultra")
    with pytest.raises(ZvukConfigError):
        resolve_quality({})


async def test_missing_token_raises_config_error_on_api_call() -> None:
    provider = ZvukProvider({})
    with pytest.raises(ZvukConfigError, match="SUBSHIM_ZVUK_TOKEN"):
        await provider.search("query")
    with pytest.raises(ZvukConfigError, match="SUBSHIM_ZVUK_TOKEN"):
        await provider.get_track("zvuk:1")


async def test_constructed_client_uses_rate_limit_five(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[tuple[str, int | None]] = []

    def factory(token: str, rate_limit: int | None = None) -> FakeZvukClient:
        captured.append((token, rate_limit))
        return FakeZvukClient(search=make_search(tracks=[make_track_raw()]))

    monkeypatch.setattr(api_module, "ClientAsync", factory)
    provider = ZvukProvider({"token": "cfg-token"})
    result = await provider.search("hello")
    assert len(result) == 1
    assert captured == [("cfg-token", 5)]


async def test_env_token_is_used_when_config_has_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SUBSHIM_ZVUK_TOKEN", "env-token")
    captured: list[tuple[str, int | None]] = []

    def factory(token: str, rate_limit: int | None = None) -> FakeZvukClient:
        captured.append((token, rate_limit))
        return FakeZvukClient(search=make_search(tracks=[]))

    monkeypatch.setattr(api_module, "ClientAsync", factory)
    provider = ZvukProvider({})
    assert await provider.search("hello") == []
    assert captured == [("env-token", 5)]


async def test_init_profile_none_is_tolerated_and_init_runs_once() -> None:
    fake = FakeZvukClient(
        init=None,
        search=make_search(tracks=[make_track_raw()]),
    )
    provider = ZvukProvider({"token": "tok"}, client=fake)
    assert len(await provider.search("one")) == 1
    assert len(await provider.search("two")) == 1
    assert fake.call_names() == ["init", "search", "search"]


@pytest.mark.parametrize(
    ("error", "expected", "message"),
    [
        (BotDetectedError("bot"), ZvukUnavailableError, "418"),
        (UnauthorizedError("denied"), ZvukAuthError, "login failed"),
        (TimedOutError("timeout"), ZvukUnavailableError, "timed out"),
        (NetworkError("down"), ZvukUnavailableError, "unavailable"),
    ],
)
async def test_init_error_mapping(
    error: Exception, expected: type[Exception], message: str
) -> None:
    fake = FakeZvukClient(init=error, search=make_search(tracks=[]))
    provider = ZvukProvider({"token": "tok"}, client=fake)
    with pytest.raises(expected, match=message):
        await provider.search("query")
    assert fake.call_names() == ["init"]


@pytest.mark.parametrize(
    ("error", "expected", "message"),
    [
        (BotDetectedError("bot"), ZvukUnavailableError, "418"),
        (UnauthorizedError("denied"), ZvukAuthError, "login failed"),
        (TimedOutError("timeout"), ZvukUnavailableError, "timed out"),
        (NetworkError("down"), ZvukUnavailableError, "unavailable"),
        (BadRequestError("bad"), ZvukAPIError, "rejected"),
        (GraphQLError("gql"), ZvukAPIError, "returned an error"),
    ],
)
async def test_search_error_mapping_without_retry(
    error: Exception, expected: type[Exception], message: str
) -> None:
    fake = FakeZvukClient(init=None, search=error)
    provider = ZvukProvider({"token": "tok"}, client=fake)
    with pytest.raises(expected, match=message):
        await provider.search("query")
    assert fake.call_names() == ["init", "search"]


async def test_search_not_found_is_empty() -> None:
    fake = FakeZvukClient(init=None, search=NotFoundError("missing"))
    provider = ZvukProvider({"token": "tok"}, client=fake)
    assert await provider.search("query") == []


async def test_rate_limit_applies_retry_after_cooldown() -> None:
    fake = FakeZvukClient(
        init=None,
        search=RateLimitError("limited", retry_after=7),
    )
    provider = ZvukProvider({"token": "tok"}, client=fake)
    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)

    provider._api._sleep = fake_sleep
    with pytest.raises(ZvukRateLimitError) as exc_info:
        await provider.search("query")
    assert exc_info.value.retry_after == 7
    assert fake.call_names() == ["init", "search"]
    assert delays == []
    assert provider._api._cooldown_until > time.monotonic()

    fake.responses["search"] = make_search(tracks=[make_track_raw()])
    result = await provider.search("again")
    assert len(result) == 1
    assert len(delays) == 1
    assert 0 < delays[0] <= 7


def test_rate_limit_retry_after_fallback_and_cap() -> None:
    provider = ZvukProvider({"token": "tok"}, client=FakeZvukClient())
    api = provider._api
    assert api._cooldown_seconds(None) == 60
    assert api._cooldown_seconds("15") == 15
    assert api._cooldown_seconds(999) == 300
    assert api._cooldown_seconds(-1) == 0


async def test_cover_fetches_without_token_or_root_referer() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=b"image-bytes")

    http = _http_client(handler)
    provider = ZvukProvider({"token": "secret-token"}, http_client=http)
    try:
        data = await provider.get_cover("zvuk:cover:/static/cover.jpg?x=1")
    finally:
        await provider.close()
    assert data == b"image-bytes"
    assert len(requests) == 1
    request = requests[0]
    assert request.url.path == "/static/cover.jpg"
    assert dict(request.url.params) == {"x": "1", "size": "1000x1000"}
    assert "X-Auth-Token" not in request.headers
    assert request.headers.get("Referer") is None
    assert request.headers["Origin"] == "https://zvuk.com"
    assert request.headers["User-Agent"].startswith("Mozilla/5.0")
    assert "secret-token" not in str(request.url)


async def test_cover_accepts_https_cdn_url_and_cover_prefix() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=b"png")

    http = _http_client(handler)
    provider = ZvukProvider({"token": "tok"}, http_client=http)
    try:
        data = await provider.get_cover("cover:https://cdn.zvuk.com/art.png?size=50x50")
    finally:
        await provider.close()
    assert data == b"png"
    assert requests[0].url.host == "cdn.zvuk.com"
    assert requests[0].url.params["size"] == "1000x1000"


@pytest.mark.parametrize(
    "cover_id",
    [
        _legacy_cover_id(),
        _legacy_cover_id(
            "https://cdn-image.zvuk.com/pic?hash=abc123&size=50x50&type=release"
        ),
        f"zvuk:cover:https://cdn-image.zvuk.com/pic?hash=abc123&size={{size}}&type=release",
    ],
    ids=["legacy-template", "legacy-explicit-size", "raw-url"],
)
async def test_cover_accepts_legacy_base64_and_raw_url_ids(cover_id: str) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            content=b"image-bytes",
            headers={"Content-Type": "image/jpeg"},
        )

    http = _http_client(handler)
    provider = ZvukProvider({"token": "tok"}, http_client=http)
    try:
        assert await provider.get_cover(cover_id) == b"image-bytes"
    finally:
        await provider.close()
    assert len(requests) == 1
    request = requests[0]
    assert request.url.scheme == "https"
    assert request.url.host == "cdn-image.zvuk.com"
    assert request.url.path == "/pic"
    assert dict(request.url.params) == {
        "hash": "abc123",
        "size": "1000x1000",
        "type": "release",
    }


@pytest.mark.parametrize(
    ("cover_id", "expected_path", "expected_params"),
    [
        (
            f"zvuk:cover:{_LEGACY_COVER_URL}",
            "/pic",
            {"hash": "abc123", "size": "1000x1000", "type": "release"},
        ),
        (
            "zvuk:cover:https://cdn-image.zvuk.com/pic?hash=abc123&size=50x50&type=release",
            "/pic",
            {"hash": "abc123", "size": "1000x1000", "type": "release"},
        ),
        (
            "zvuk:cover:https://cdn-image.zvuk.com/pic?hash=abc123&type=release",
            "/pic",
            {"hash": "abc123", "size": "1000x1000", "type": "release"},
        ),
        (
            "zvuk:cover:https://cdn-image.zvuk.com/pic/{size}/abc.jpg",
            "/pic/1000x1000/abc.jpg",
            {"size": "1000x1000"},
        ),
        (
            _legacy_cover_id(_LEGACY_COVER_URL),
            "/pic",
            {"hash": "abc123", "size": "1000x1000", "type": "release"},
        ),
    ],
    ids=[
        "raw-template",
        "raw-explicit-size",
        "raw-no-size",
        "raw-path-placeholder",
        "legacy-base64-template",
    ],
)
async def test_cover_fetch_resolves_size_variants_and_legacy_base64(
    cover_id: str,
    expected_path: str,
    expected_params: dict[str, str],
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=b"image-bytes")

    http = _http_client(handler)
    provider = ZvukProvider({"token": "tok"}, http_client=http)
    try:
        assert await provider.get_cover(cover_id) == b"image-bytes"
    finally:
        await provider.close()
    assert len(requests) == 1
    assert requests[0].url.path == expected_path
    assert dict(requests[0].url.params) == expected_params


async def test_emitted_cover_ids_resolve_size_placeholder_and_are_stable() -> None:
    release = make_release_raw(image_src=_LEGACY_COVER_URL)
    artist = make_artist_raw(image_src=_LEGACY_COVER_URL)
    fake = FakeZvukClient(
        init=None,
        search=make_search(tracks=[make_track_raw(release=release)]),
        get_release=release,
        get_artists=[artist],
    )
    provider = ZvukProvider({"token": "tok"}, client=fake)
    expected = f"zvuk:cover:{_CONCRETE_COVER_URL}"

    first = (await provider.search("q"))[0]
    again = (await provider.search("q"))[0]
    album = await provider.get_album("10")
    artist_result = await provider.get_artist("20")

    assert first.cover_url == expected
    assert "{size}" not in first.cover_url
    assert again.cover_url == first.cover_url
    assert album is not None
    assert album.cover_url == expected
    assert artist_result is not None
    assert artist_result.cover_url == expected
    assert artist_result.artist_image_url == expected


@pytest.mark.parametrize(
    "cover_id",
    [
        _legacy_cover_id("not a url"),
        _legacy_cover_id("https://evil.example/image.jpg"),
        f"zvuk:cover:{base64.b64encode(b'\\xff\\xfe').decode('ascii')}",
        "zvuk:cover:!!!not-base64!!!",
        "zvuk:cover:aGVsbG8",
    ],
    ids=[
        "base64-non-url",
        "base64-non-zvuk-url",
        "base64-invalid-utf8",
        "invalid-base64",
        "base64-unpadded-non-url",
    ],
)
async def test_cover_rejects_malformed_legacy_base64_and_url(
    cover_id: str,
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=b"never")

    http = _http_client(handler)
    provider = ZvukProvider({"token": "tok"}, http_client=http)
    try:
        assert await provider.get_cover(cover_id) is None
    finally:
        await provider.close()
    assert requests == []


@pytest.mark.parametrize(
    "cover_id",
    [
        "",
        "zvuk:",
        "zvuk:cover:",
        "zvuk:cover:https://evil.example/image.jpg",
        "zvuk:cover:https://evil.example/pic?size={size}&type=release",
        "cover:not-a-url",
    ],
)
async def test_cover_rejects_empty_and_non_zvuk_urls(
    cover_id: str,
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=b"never")

    http = _http_client(handler)
    provider = ZvukProvider({"token": "tok"}, http_client=http)
    try:
        assert await provider.get_cover(cover_id) is None
    finally:
        await provider.close()
    assert requests == []


async def test_cover_missing_and_404_return_none() -> None:
    for status in (400, 403, 404):
        http = _http_client(lambda _request, s=status: httpx.Response(s))
        provider = ZvukProvider({"token": "tok"}, http_client=http)
        try:
            assert await provider.get_cover("zvuk:cover:/a.jpg") is None
        finally:
            await provider.close()


async def test_cover_works_without_token_configured() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=b"image")

    http = _http_client(handler)
    provider = ZvukProvider({}, http_client=http)
    try:
        assert await provider.get_cover("zvuk:cover:/a.jpg") == b"image"
    finally:
        await provider.close()
    assert "X-Auth-Token" not in requests[0].headers


async def test_cover_418_and_429_mapping() -> None:
    http = _http_client(lambda _request: httpx.Response(418))
    provider = ZvukProvider({"token": "tok"}, http_client=http)
    try:
        with pytest.raises(ZvukUnavailableError, match="418"):
            await provider.get_cover("zvuk:cover:/a.jpg")
    finally:
        await provider.close()

    calls = 0

    def limited(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429, headers={"Retry-After": "5"})

    http = _http_client(limited)
    provider = ZvukProvider({"token": "tok"}, http_client=http)
    try:
        with pytest.raises(ZvukRateLimitError) as exc_info:
            await provider.get_cover("zvuk:cover:/a.jpg")
    finally:
        await provider.close()
    assert exc_info.value.retry_after == 5
    assert calls == 1
    assert provider._api._cooldown_until > time.monotonic()


async def test_cover_failure_does_not_leak_token() -> None:
    http = _http_client(lambda _request: httpx.Response(500))
    provider = ZvukProvider({"token": "super-secret"}, http_client=http)
    try:
        with pytest.raises(ZvukAPIError) as exc_info:
            await provider.get_cover("zvuk:cover:/a.jpg")
    finally:
        await provider.close()
    assert "super-secret" not in str(exc_info.value)


async def test_default_stream_uses_high_mp3_and_media_headers() -> None:
    signed_url = "https://cdn.zvuk.com/stream/abc?signature=high-secret"
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            content=b"mp3-bytes",
            headers={"Content-Type": "audio/mpeg", "Content-Length": "9"},
        )

    fake = FakeZvukClient(
        init=None,
        get_stream_urls=[
            make_stream(
                mid="https://cdn.zvuk.com/mid",
                high=signed_url,
                flac="https://cdn.zvuk.com/flac",
                flacdrm="https://cdn.zvuk.com/drm",
            )
        ],
    )
    http = _http_client(handler)
    provider = ZvukProvider({"token": "tok"}, client=fake, http_client=http)
    try:
        handle = await provider.open_stream("zvuk:100")
        assert handle.content_type == "audio/mpeg"
        assert handle.content_length == 9
        data = b"".join([chunk async for chunk in handle])
    finally:
        await provider.close()
    assert data == b"mp3-bytes"
    assert len(requests) == 1
    assert str(requests[0].url) == signed_url
    assert requests[0].headers["Referer"] == "https://zvuk.com/"
    assert requests[0].headers["Origin"] == "https://zvuk.com"
    assert "X-Auth-Token" not in requests[0].headers


async def test_lossless_stream_uses_only_direct_flac_mp4() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=b"mp4-flac")

    fake = FakeZvukClient(
        init=None,
        get_stream_urls=[
            make_stream(
                mid="https://cdn.zvuk.com/mid",
                high="https://cdn.zvuk.com/high",
                flac="https://cdn.zvuk.com/flac",
                flacdrm="https://cdn.zvuk.com/drm",
            )
        ],
    )
    http = _http_client(handler)
    provider = ZvukProvider(
        {"token": "tok", "quality": "lossless"},
        client=fake,
        http_client=http,
    )
    try:
        handle = await provider.open_stream("zvuk:100")
        assert handle.content_type == "audio/mp4"
        data = b"".join([chunk async for chunk in handle])
    finally:
        await provider.close()
    assert data == b"mp4-flac"
    assert str(requests[0].url) == "https://cdn.zvuk.com/flac"


async def test_lossless_never_selects_flacdrm() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=b"mp3")

    fake = FakeZvukClient(
        init=None,
        get_stream_urls=[
            make_stream(
                mid="https://cdn.zvuk.com/mid",
                high="https://cdn.zvuk.com/high",
                flac=None,
                flacdrm="https://cdn.zvuk.com/drm",
            )
        ],
    )
    http = _http_client(handler)
    provider = ZvukProvider({"token": "tok"}, client=fake, http_client=http)
    try:
        handle = await provider.open_stream("zvuk:100", quality=Quality.LOSSLESS)
        assert handle.content_type == "audio/mpeg"
        _ = b"".join([chunk async for chunk in handle])
    finally:
        await provider.close()
    assert str(requests[0].url) == "https://cdn.zvuk.com/high"
    assert all("drm" not in str(request.url) for request in requests)


async def test_lossless_raises_when_only_drm_flac_exists() -> None:
    fake = FakeZvukClient(
        init=None,
        get_stream_urls=[
            make_stream(mid="", high=None, flac=None, flacdrm="https://cdn/drm")
        ],
    )
    provider = ZvukProvider({"token": "tok"}, client=fake)
    with pytest.raises(ZvukUnavailableError, match="No playable"):
        await provider.open_stream("zvuk:100", quality=Quality.LOSSLESS)


async def test_high_falls_back_to_mid_and_mid_uses_mid() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, content=b"x")

    fake = FakeZvukClient(
        init=None,
        get_stream_urls=[make_stream(mid="https://cdn/mid", high=None, flac=None)],
    )
    http = _http_client(handler)
    provider = ZvukProvider({"token": "tok"}, client=fake, http_client=http)
    try:
        handle = await provider.open_stream("zvuk:100")
        _ = b"".join([chunk async for chunk in handle])
        handle_mid = await provider.open_stream("zvuk:100", quality=Quality.MEDIUM)
        _ = b"".join([chunk async for chunk in handle_mid])
    finally:
        await provider.close()
    assert seen == ["https://cdn/mid", "https://cdn/mid"]


async def test_no_stream_urls_raises_unavailable() -> None:
    fake = FakeZvukClient(init=None, get_stream_urls=[])
    provider = ZvukProvider({"token": "tok"}, client=fake)
    with pytest.raises(ZvukUnavailableError, match="No playable"):
        await provider.open_stream("zvuk:100")


async def test_stream_http_418_is_unavailable_without_retry() -> None:
    requests = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        return httpx.Response(418)

    fake = FakeZvukClient(
        init=None,
        get_stream_urls=[make_stream(high="https://cdn/high")],
    )
    http = _http_client(handler)
    provider = ZvukProvider({"token": "tok"}, client=fake, http_client=http)
    try:
        with pytest.raises(ZvukUnavailableError, match="418"):
            await provider.open_stream("zvuk:100")
    finally:
        await provider.close()
    assert requests == 1


async def test_stream_http_429_applies_cooldown() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "4"})

    fake = FakeZvukClient(
        init=None,
        get_stream_urls=[make_stream(high="https://cdn/high")],
    )
    http = _http_client(handler)
    provider = ZvukProvider({"token": "tok"}, client=fake, http_client=http)
    try:
        with pytest.raises(ZvukRateLimitError) as exc_info:
            await provider.open_stream("zvuk:100")
    finally:
        await provider.close()
    assert exc_info.value.retry_after == 4
    assert provider._api._cooldown_until > time.monotonic()


async def test_stream_network_error_is_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    fake = FakeZvukClient(
        init=None,
        get_stream_urls=[make_stream(high="https://cdn/high")],
    )
    http = _http_client(handler)
    provider = ZvukProvider({"token": "tok"}, client=fake, http_client=http)
    try:
        with pytest.raises(ZvukUnavailableError):
            await provider.open_stream("zvuk:100")
    finally:
        await provider.close()


async def test_token_and_signed_stream_url_are_not_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_token = "super-secret-token"
    signed_url = "https://cdn.zvuk.com/audio?signature=top-secret-signature"

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"audio")

    fake = FakeZvukClient(
        init=None,
        get_stream_urls=[make_stream(high=signed_url)],
        search=make_search(tracks=[make_track_raw()]),
    )
    http = _http_client(handler)
    provider = ZvukProvider({"token": secret_token}, client=fake, http_client=http)
    try:
        with caplog.at_level(logging.DEBUG, logger="subshim_provider_zvuk"):
            await provider.search("query")
            handle = await provider.open_stream("zvuk:100")
            _ = b"".join([chunk async for chunk in handle])
            await provider.get_cover("zvuk:cover:/cover.jpg")
    finally:
        await provider.close()
    assert secret_token not in caplog.text
    assert signed_url not in caplog.text


@pytest.mark.parametrize(
    ("kind", "cursor_variable"),
    [
        ("tracks", "trackCursor"),
        ("artists", "artistsCursor"),
        ("releases", "releasesCursor"),
        ("playlists", "playlistsCursor"),
    ],
)
async def test_search_block_sends_variables_declared_by_search_graphql(
    kind: SearchKind, cursor_variable: str
) -> None:
    item = make_raw_search_item(kind, "100", "Item")
    payload = {
        "search": {
            kind: {
                "page": {"total": 1, "cursor": "next-cursor"},
                "score": 1.0,
                "items": [item],
            }
        }
    }
    fake = FakeZvukClient(init=None, graphql=payload)
    api = ZvukAPI("tok", client=fake)

    block = await api.search_block("query", kind=kind, limit=7, cursor="page-cursor")
    assert block is not None
    assert [str(entry.id) for entry in block.items] == ["100"]
    assert block.page.cursor == "next-cursor"
    assert block.page.total == 1

    graphql_call = next(call for call in fake.calls if call[0] == "graphql")
    _name, args, kwargs = graphql_call
    assert kwargs == {}
    assert isinstance(args[0], str) and args[0]
    assert args[1] == "search"
    assert args[2] == {
        "query": "query",
        "limit": 7,
        "tracks": kind == "tracks",
        "artists": kind == "artists",
        "releases": kind == "releases",
        "playlists": kind == "playlists",
        cursor_variable: "page-cursor",
    }

    await api.search_block("query", kind=kind, limit=7)
    graphql_calls = [call for call in fake.calls if call[0] == "graphql"]
    assert len(graphql_calls) == 2
    assert cursor_variable not in graphql_calls[1][1][2]


async def test_search_paths_cap_limit_at_server_max() -> None:
    item = make_raw_search_item("tracks", "100", "Item")
    payload = {
        "search": {
            "tracks": {
                "page": {"total": 1, "cursor": None},
                "score": 1.0,
                "items": [item],
            }
        }
    }
    fake = FakeZvukClient(init=None, graphql=payload, search=make_search(tracks=[]))
    api = ZvukAPI("tok", client=fake)

    await api.search_block("query", kind="tracks", limit=500)
    graphql_call = next(call for call in fake.calls if call[0] == "graphql")
    assert graphql_call[1][2]["limit"] == 100

    await api.search("query", limit=500, tracks=True, artists=False, releases=False)
    search_call = next(call for call in fake.calls if call[0] == "search")
    assert search_call[2]["limit"] == 100


async def test_library_api_wrappers_forward_arguments() -> None:
    fake = FakeZvukClient(
        init=None,
        get_collection=SimpleNamespace(artists=[], releases=[], tracks=[]),
        get_tracks=[SimpleNamespace(id="t1")],
        get_artists=[SimpleNamespace(id="a1")],
    )
    api = ZvukAPI("tok", client=fake)

    collection = await api.get_collection()
    assert collection.artists == []
    tracks = await api.get_tracks(["t1"])
    assert [str(track.id) for track in tracks] == ["t1"]
    plain_artists = await api.get_artists(["a1"])
    assert [str(artist.id) for artist in plain_artists] == ["a1"]
    paged_artists = await api.get_artists(
        ["a1"], with_releases=True, releases_limit=100, releases_offset=100
    )
    assert [str(artist.id) for artist in paged_artists] == ["a1"]
    assert [call for call in fake.calls if call[0] != "init"] == [
        ("get_collection", (), {}),
        ("get_tracks", (["t1"],), {}),
        ("get_artists", (["a1"],), {"with_releases": True}),
        (
            "get_artists",
            (["a1"],),
            {
                "with_releases": True,
                "releases_limit": 100,
                "releases_offset": 100,
            },
        ),
    ]


async def test_starred_api_wrappers_forward_arguments() -> None:
    fake = FakeZvukClient(
        init=None,
        get_liked_tracks=[SimpleNamespace(id="100")],
        like_track=True,
        unlike_track=False,
    )
    api = ZvukAPI("tok", client=fake)

    liked = await api.get_liked_tracks()
    assert [str(track.id) for track in liked] == ["100"]
    assert await api.like_track("100") is True
    assert await api.unlike_track("101") is False
    assert [call for call in fake.calls if call[0] != "init"] == [
        ("get_liked_tracks", (), {}),
        ("like_track", ("100",), {}),
        ("unlike_track", ("101",), {}),
    ]


async def test_similar_songs_api_wrappers_forward_arguments() -> None:
    fake = FakeZvukClient(
        init=None,
        get_artists=[SimpleNamespace(id="a1")],
        synthesis_playlist_build=SimpleNamespace(id="syn1"),
        get_playlist_tracks=[],
    )
    api = ZvukAPI("tok", client=fake)

    artists = await api.get_artists(["a1"], with_related_artists=True)
    playlist = await api.synthesis_playlist_build("a1", "a2")
    tracks = await api.get_playlist_tracks("syn1", limit=5, offset=0)

    assert [str(artist.id) for artist in artists] == ["a1"]
    assert playlist.id == "syn1"
    assert tracks == []
    assert [call for call in fake.calls if call[0] != "init"] == [
        (
            "get_artists",
            (["a1"],),
            {"with_releases": True, "with_related_artists": True},
        ),
        ("synthesis_playlist_build", ("a1", "a2"), {}),
        ("get_playlist_tracks", ("syn1",), {"limit": 5, "offset": 0}),
    ]


async def test_starred_api_wrappers_translate_errors() -> None:
    fake = FakeZvukClient(
        init=None,
        get_liked_tracks=GraphQLError("liked failed"),
        like_track=GraphQLError("like failed"),
        unlike_track=NotFoundError("missing"),
    )
    api = ZvukAPI("tok", client=fake)

    with pytest.raises(ZvukAPIError):
        await api.get_liked_tracks()
    with pytest.raises(ZvukAPIError):
        await api.like_track("100")
    with pytest.raises(ZvukNotFoundError):
        await api.unlike_track("100")


async def test_playlist_mutation_api_wrappers_forward_arguments() -> None:
    fake = FakeZvukClient(
        init=None,
        create_playlist="77",
        update_playlist=True,
        delete_playlist=True,
    )
    api = ZvukAPI("tok", client=fake)

    assert await api.create_playlist("Mix", ["1", "2"]) == "77"
    assert await api.update_playlist("30", ["1"], name="Renamed") is True
    assert await api.delete_playlist("30") is True

    assert [call for call in fake.calls if call[0] != "init"] == [
        ("create_playlist", ("Mix",), {"track_ids": ["1", "2"]}),
        ("update_playlist", ("30", ["1"]), {"name": "Renamed"}),
        ("delete_playlist", ("30",), {}),
    ]


async def test_playlist_mutation_graphql_not_found_maps_to_not_found() -> None:
    fake = FakeZvukClient(
        init=None,
        create_playlist=GraphQLError("Some other failure"),
        update_playlist=GraphQLError("Playlist not found"),
        delete_playlist=GraphQLError("GraphQL error: Playlist not found"),
    )
    api = ZvukAPI("tok", client=fake)

    with pytest.raises(ZvukNotFoundError) as update_exc:
        await api.update_playlist("404", [], name=None)
    assert isinstance(update_exc.value.__cause__, GraphQLError)
    with pytest.raises(ZvukNotFoundError):
        await api.delete_playlist("404")
    with pytest.raises(ZvukAPIError):
        await api.create_playlist("X", [])
