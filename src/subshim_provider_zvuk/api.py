"""Async wrapper around the ``zvuk-music`` client.

The wrapper owns configuration resolution (manual token and optional stream
quality preference), lazy client construction, error translation, rate-limit
cooldowns, and media fetches for cover art and streams. It never logs tokens
or signed stream URLs.
"""

from __future__ import annotations

import asyncio
import inspect
import os
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, Literal, TypeVar

import httpx
from subshim.core.models import Quality, StreamHandle
from zvuk_music.client_async import ClientAsync
from zvuk_music.exceptions import (
    BadRequestError,
    BotDetectedError,
    GraphQLError,
    NetworkError,
    NotFoundError,
    QualityNotAvailableError,
    RateLimitError,
    SubscriptionRequiredError,
    TimedOutError,
    UnauthorizedError,
    ZvukMusicError,
)
from zvuk_music.models.search import Search as ZvukSearch
from zvuk_music.utils.graphql import load_query

__all__ = [
    "ENV_QUALITY",
    "ENV_TOKEN",
    "SearchKind",
    "ZVUK_SEARCH_MAX_LIMIT",
    "ZvukAPI",
    "ZvukAPIError",
    "ZvukAuthError",
    "ZvukConfigError",
    "ZvukError",
    "ZvukNotFoundError",
    "ZvukRateLimitError",
    "ZvukUnavailableError",
    "resolve_quality",
    "resolve_token",
]

ENV_TOKEN = "SUBSHIM_ZVUK_TOKEN"  # noqa: S105 - env var name, not a secret
ENV_QUALITY = "SUBSHIM_ZVUK_QUALITY"
ZVUK_SEARCH_MAX_LIMIT = 100

_REQUEST_RATE_LIMIT = 5
_DEFAULT_RETRY_AFTER_SECONDS = 60
_MAX_RETRY_AFTER_SECONDS = 300
_MEDIA_TIMEOUT_SECONDS = 30.0

SearchKind = Literal["tracks", "artists", "releases", "playlists"]

# The bundled search.graphql declares $trackCursor, $artistsCursor,
# $releasesCursor and $playlistsCursor. zvuk-music 0.6.6 ClientAsync.search
# sends artistCursor/releaseCursor/playlistCursor instead, so only the track
# cursor works through the high-level client.
_SEARCH_CURSOR_VARIABLES: dict[SearchKind, str] = {
    "tracks": "trackCursor",
    "artists": "artistsCursor",
    "releases": "releasesCursor",
    "playlists": "playlistsCursor",
}

_BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)

_QUALITY_ALIASES: dict[str, Quality] = {
    "high": Quality.HIGH,
    "320": Quality.HIGH,
    "mp3_320": Quality.HIGH,
    "mid": Quality.MEDIUM,
    "medium": Quality.MEDIUM,
    "128": Quality.MEDIUM,
    "mp3_128": Quality.MEDIUM,
    "low": Quality.LOW,
    "lossless": Quality.LOSSLESS,
    "flac": Quality.LOSSLESS,
}

_T = TypeVar("_T")
_Sleep = Callable[[float], Awaitable[None]]


class ZvukError(Exception):
    """Base class for provider errors."""


class ZvukConfigError(ZvukError, ValueError):
    """Provider configuration is missing or invalid."""


class ZvukAPIError(ZvukError):
    """A Zvuk API request failed."""


class ZvukNotFoundError(ZvukAPIError):
    """The requested Zvuk resource does not exist."""


class ZvukAuthError(ZvukAPIError):
    """Zvuk rejected the configured token."""


class ZvukUnavailableError(ZvukAPIError):
    """Zvuk is temporarily unavailable (network, timeout, or anti-bot block)."""


class ZvukRateLimitError(ZvukAPIError):
    """Zvuk rate limit was hit; a cooldown has been applied."""

    def __init__(
        self,
        message: str = "Zvuk rate limit exceeded",
        *,
        retry_after: int | None = None,
    ) -> None:
        self.retry_after = retry_after
        super().__init__(message)


def resolve_token(config: dict[str, Any]) -> str | None:
    """Resolve the manual Zvuk token from provider config or environment."""
    candidates: list[Any] = [config.get("token")]
    extra = config.get("extra")
    if isinstance(extra, dict):
        candidates.append(extra.get("token"))
    candidates.append(os.environ.get(ENV_TOKEN))
    for raw in candidates:
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return None


def resolve_quality(config: dict[str, Any]) -> Quality:
    """Resolve the provider-only default stream quality preference.

    Precedence: ``config["quality"]`` / ``config["extra"]["quality"]``,
    then ``SUBSHIM_ZVUK_QUALITY``, then default ``high``.
    """
    raw: Any = config.get("quality")
    extra = config.get("extra")
    if raw is None and isinstance(extra, dict):
        raw = extra.get("quality")
    if raw is None:
        raw = os.environ.get(ENV_QUALITY)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return Quality.HIGH
    if isinstance(raw, Quality):
        return raw
    if not isinstance(raw, str):
        raise ZvukConfigError("Zvuk quality must be one of: high, mid, lossless (flac)")
    normalized = raw.strip().lower().replace("-", "_")
    quality = _QUALITY_ALIASES.get(normalized)
    if quality is None:
        raise ZvukConfigError("Zvuk quality must be one of: high, mid, lossless (flac)")
    return quality


async def _default_sleep(delay: float) -> None:
    await asyncio.sleep(delay)


class ZvukAPI:
    """Lazy, error-translating wrapper around ``ClientAsync``."""

    def __init__(
        self,
        token: str | None,
        *,
        quality: Quality = Quality.HIGH,
        client: Any | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._token = token
        self.configured_quality = quality
        self._client: Any | None = client
        self._injected_client = client is not None
        self._initialized = False
        self._client_lock = asyncio.Lock()
        self._http = http_client
        self._cooldown_until = 0.0
        self._sleep: _Sleep = _default_sleep

    # --- configuration / lifecycle --------------------------------------

    def _require_token(self) -> str:
        if not self._token:
            raise ZvukConfigError(
                "Zvuk token is not configured: set config['token'] or the "
                f"{ENV_TOKEN} environment variable"
            )
        return self._token

    async def _get_client(self) -> Any:
        if self._client is not None and self._initialized:
            return self._client
        async with self._client_lock:
            if self._client is None:
                token = self._require_token()
                self._client = ClientAsync(token, rate_limit=_REQUEST_RATE_LIMIT)
            client = self._client
            if not self._initialized:
                init = getattr(client, "init", None)
                try:
                    if callable(init):
                        result = init()
                        if inspect.isawaitable(result):
                            await self._guarded(result)
                except Exception:
                    if not self._injected_client:
                        self._client = None
                    raise
                self._initialized = True
            return client

    async def _get_http(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=_MEDIA_TIMEOUT_SECONDS)
        return self._http

    async def close(self) -> None:
        if self._http is not None:
            await self._http.aclose()

    # --- error translation / cooldown -----------------------------------

    async def _guarded(self, awaitable: Awaitable[_T]) -> _T:
        await self._wait_for_cooldown()
        try:
            return await awaitable
        except RateLimitError as exc:
            wait = self._cooldown_seconds(exc.retry_after)
            self._apply_cooldown(wait)
            raise ZvukRateLimitError(
                "Zvuk API rate limit exceeded; retry after cooldown",
                retry_after=wait,
            ) from exc
        except BotDetectedError as exc:
            raise ZvukUnavailableError(
                "Zvuk service is unavailable (anti-bot challenge, HTTP 418)"
            ) from exc
        except UnauthorizedError as exc:
            raise ZvukAuthError("Zvuk login failed: token rejected") from exc
        except TimedOutError as exc:
            raise ZvukUnavailableError("Zvuk request timed out") from exc
        except NetworkError as exc:
            raise ZvukUnavailableError(
                "Zvuk service is temporarily unavailable"
            ) from exc
        except NotFoundError as exc:
            raise ZvukNotFoundError("Zvuk resource not found") from exc
        except BadRequestError as exc:
            raise ZvukAPIError("Zvuk rejected the request") from exc
        except (SubscriptionRequiredError, QualityNotAvailableError) as exc:
            raise ZvukUnavailableError("Zvuk stream is not available") from exc
        except GraphQLError as exc:
            if "playlist not found" in str(exc).lower():
                raise ZvukNotFoundError("Zvuk playlist not found") from exc
            raise ZvukAPIError("Zvuk API returned an error") from exc
        except ZvukMusicError as exc:
            raise ZvukAPIError("Zvuk API request failed") from exc

    async def _wait_for_cooldown(self) -> None:
        remaining = self._cooldown_until - time.monotonic()
        if remaining > 0:
            await self._sleep(remaining)

    def _apply_cooldown(self, seconds: int) -> None:
        if seconds <= 0:
            return
        target = time.monotonic() + seconds
        if target > self._cooldown_until:
            self._cooldown_until = target

    @staticmethod
    def _parse_retry_after(raw: Any) -> int | None:
        if isinstance(raw, bool) or raw is None:
            return None
        if isinstance(raw, (int, float)):
            return int(raw)
        if isinstance(raw, str) and raw.strip().isdigit():
            return int(raw.strip())
        return None

    def _cooldown_seconds(self, raw: Any) -> int:
        parsed = self._parse_retry_after(raw)
        if parsed is None:
            return _DEFAULT_RETRY_AFTER_SECONDS
        if parsed <= 0:
            return 0
        return min(parsed, _MAX_RETRY_AFTER_SECONDS)

    # --- library calls ---------------------------------------------------

    async def search(
        self,
        query: str,
        *,
        limit: int,
        tracks: bool,
        artists: bool,
        releases: bool,
    ) -> Any:
        client = await self._get_client()
        limit = max(1, min(limit, ZVUK_SEARCH_MAX_LIMIT))
        return await self._guarded(
            client.search(
                query,
                limit=limit,
                tracks=tracks,
                artists=artists,
                releases=releases,
                playlists=False,
                podcasts=False,
                episodes=False,
                profiles=False,
                books=False,
            )
        )

    async def search_block(
        self,
        query: str,
        *,
        kind: SearchKind,
        limit: int,
        cursor: str | None = None,
    ) -> Any:
        """Fetch one search kind with the variables declared by search.graphql.

        ``ClientAsync.search`` in zvuk-music 0.6.6 sends ``withTracks``,
        ``withArtists`` and friends, which do not match the query's
        ``$tracks``/``$artists``/... variables, and sends misspelled cursor
        names for everything but tracks. Calling the bundled GraphQL transport
        directly sends the declared names.
        """
        client = await self._get_client()
        variables: dict[str, Any] = {
            "query": query,
            "limit": max(1, min(limit, ZVUK_SEARCH_MAX_LIMIT)),
            "tracks": kind == "tracks",
            "artists": kind == "artists",
            "releases": kind == "releases",
            "playlists": kind == "playlists",
        }
        if cursor:
            variables[_SEARCH_CURSOR_VARIABLES[kind]] = cursor
        result = await self._guarded(
            client._request.graphql(load_query("search"), "search", variables)
        )
        data = result.get("search") if isinstance(result, dict) else None
        if not isinstance(data, dict):
            return None
        parsed = ZvukSearch.de_json(data, client)
        return getattr(parsed, kind, None) if parsed is not None else None

    async def get_collection(self) -> Any:
        client = await self._get_client()
        return await self._guarded(client.get_collection())

    async def get_liked_tracks(self) -> Any:
        client = await self._get_client()
        return await self._guarded(client.get_liked_tracks())

    async def like_track(self, raw_id: str) -> bool:
        client = await self._get_client()
        result = await self._guarded(client.like_track(raw_id))
        return bool(result)

    async def unlike_track(self, raw_id: str) -> bool:
        client = await self._get_client()
        result = await self._guarded(client.unlike_track(raw_id))
        return bool(result)

    async def get_tracks(self, raw_ids: list[str]) -> Any:
        client = await self._get_client()
        return await self._guarded(client.get_tracks(raw_ids))

    async def get_track(self, raw_id: str) -> Any:
        client = await self._get_client()
        return await self._guarded(client.get_track(raw_id))

    async def get_album(self, raw_id: str) -> Any:
        client = await self._get_client()
        return await self._guarded(client.get_release(raw_id))

    async def get_releases(self, raw_ids: list[str]) -> Any:
        client = await self._get_client()
        return await self._guarded(client.get_releases(raw_ids))

    async def get_artists(
        self,
        raw_ids: list[str],
        *,
        with_releases: bool = True,
        releases_limit: int | None = None,
        releases_offset: int | None = None,
        with_related_artists: bool = False,
    ) -> Any:
        client = await self._get_client()
        options: dict[str, Any] = {"with_releases": with_releases}
        if releases_limit is not None:
            options["releases_limit"] = releases_limit
        if releases_offset is not None:
            options["releases_offset"] = releases_offset
        if with_related_artists:
            options["with_related_artists"] = True
        return await self._guarded(client.get_artists(raw_ids, **options))

    async def get_stream_urls(self, raw_id: str) -> Any:
        client = await self._get_client()
        return await self._guarded(client.get_stream_urls(raw_id))

    async def get_lyrics(self, raw_id: str) -> Any:
        client = await self._get_client()
        return await self._guarded(client.get_lyrics(raw_id))

    async def get_user_playlists(self) -> Any:
        client = await self._get_client()
        return await self._guarded(client.get_user_playlists())

    async def get_editorial_playlist_ids(self) -> Any:
        client = await self._get_client()
        return await self._guarded(client.get_editorial_playlist_ids())

    async def get_playlists(self, raw_ids: list[str]) -> Any:
        client = await self._get_client()
        return await self._guarded(client.get_playlists(raw_ids))

    async def get_playlist(self, raw_id: str) -> Any:
        client = await self._get_client()
        return await self._guarded(client.get_playlist(raw_id))

    async def get_playlist_tracks(self, raw_id: str, *, limit: int, offset: int) -> Any:
        client = await self._get_client()
        return await self._guarded(
            client.get_playlist_tracks(raw_id, limit=limit, offset=offset)
        )

    async def synthesis_playlist_build(
        self, first_author_id: str, second_author_id: str
    ) -> Any:
        """Build an ephemeral synthesis playlist for two artists.

        The underlying GraphQL operation is a read-only ``query``; it does not
        create a persisted user playlist.
        """
        client = await self._get_client()
        return await self._guarded(
            client.synthesis_playlist_build(first_author_id, second_author_id)
        )

    async def create_playlist(self, name: str, track_ids: list[str]) -> Any:
        client = await self._get_client()
        return await self._guarded(client.create_playlist(name, track_ids=track_ids))

    async def update_playlist(
        self,
        raw_id: str,
        track_ids: list[str],
        *,
        name: str | None = None,
    ) -> Any:
        client = await self._get_client()
        return await self._guarded(client.update_playlist(raw_id, track_ids, name=name))

    async def delete_playlist(self, raw_id: str) -> Any:
        client = await self._get_client()
        return await self._guarded(client.delete_playlist(raw_id))

    # --- media requests --------------------------------------------------

    def _media_headers(
        self, *, include_token: bool, referer: str | None = None
    ) -> dict[str, str]:
        headers = {
            "User-Agent": _BROWSER_USER_AGENT,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
            "Origin": "https://zvuk.com",
        }
        if referer is not None:
            headers["Referer"] = referer
        if include_token:
            headers["X-Auth-Token"] = self._require_token()
        return headers

    def _raise_for_media_status(
        self, status: int, retry_after_header: str | None
    ) -> None:
        if status == 418:
            raise ZvukUnavailableError(
                "Zvuk service is unavailable (anti-bot challenge, HTTP 418)"
            )
        if status == 429:
            wait = self._cooldown_seconds(retry_after_header)
            self._apply_cooldown(wait)
            raise ZvukRateLimitError(
                "Zvuk API rate limit exceeded; retry after cooldown",
                retry_after=wait,
            )
        if status in (401, 403):
            raise ZvukAuthError("Zvuk login failed: token rejected")
        if status == 404:
            raise ZvukNotFoundError("Zvuk resource not found")
        raise ZvukAPIError(f"Zvuk media request failed with HTTP {status}")

    async def fetch_cover(self, url: str) -> bytes | None:
        await self._wait_for_cooldown()
        # Covers reject the root Referer and X-Auth-Token with 403; omit both.
        headers = self._media_headers(include_token=False)
        http = await self._get_http()
        try:
            response = await http.get(url, headers=headers, follow_redirects=True)
        except httpx.TimeoutException as exc:
            raise ZvukUnavailableError("Zvuk cover request timed out") from exc
        except httpx.HTTPError as exc:
            raise ZvukUnavailableError("Zvuk cover request failed") from exc
        if response.status_code in (400, 403, 404):
            return None
        if response.status_code != 200:
            self._raise_for_media_status(
                response.status_code, response.headers.get("Retry-After")
            )
        return bytes(response.content)

    async def open_stream(self, url: str, *, content_type: str) -> StreamHandle:
        await self._wait_for_cooldown()
        headers = self._media_headers(include_token=False, referer="https://zvuk.com/")
        http = await self._get_http()
        request = http.build_request("GET", url, headers=headers)
        try:
            response = await http.send(request, stream=True, follow_redirects=True)
        except httpx.TimeoutException as exc:
            raise ZvukUnavailableError("Zvuk stream request timed out") from exc
        except httpx.HTTPError as exc:
            raise ZvukUnavailableError("Zvuk stream request failed") from exc
        if response.status_code != 200:
            status = response.status_code
            retry_after = response.headers.get("Retry-After")
            await response.aclose()
            self._raise_for_media_status(status, retry_after)
        content_length: int | None = None
        raw_length = response.headers.get("content-length")
        if raw_length is not None and raw_length.strip().isdigit():
            content_length = int(raw_length.strip())

        async def _chunks() -> AsyncIterator[bytes]:
            try:
                async for chunk in response.aiter_bytes():
                    if chunk:
                        yield chunk
            except httpx.TimeoutException as exc:
                raise ZvukUnavailableError("Zvuk stream timed out") from exc
            except httpx.HTTPError as exc:
                raise ZvukUnavailableError("Zvuk stream interrupted") from exc
            finally:
                await response.aclose()

        return StreamHandle(_chunks(), content_type, content_length)
