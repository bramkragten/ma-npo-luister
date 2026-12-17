"""
NPO Luister music source for Music Assistant.

Plays the podcasts and the live radio of NPO Luister, the audio app of the Dutch public
broadcaster. The catalogue needs no account. An NPO-id, linked in the setup, adds the
podcasts the account follows as the library, and following or unfollowing a podcast in
Music Assistant changes that list in the account too.

NPO keeps no listening progress in the account (the apps keep it on the phone), so the
resume position of an episode is the one Music Assistant keeps itself.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import AsyncGenerator, Sequence
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import aiohttp
from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import (
    ConfigEntryType,
    ContentType,
    MediaType,
    ProviderFeature,
    StreamType,
)
from music_assistant_models.errors import (
    LoginFailed,
    MediaNotFoundError,
    ResourceTemporarilyUnavailable,
    UnplayableMediaError,
)
from music_assistant_models.media_items import (
    AudioFormat,
    BrowseFolder,
    ItemMapping,
    MediaItemType,
    Podcast,
    PodcastEpisode,
    Radio,
    SearchResults,
)
from music_assistant_models.streamdetails import StreamDetails, StreamMetadata

from music_assistant.controllers.cache import use_cache
from music_assistant.helpers.podcast_parsers import rank_episodes_by_date
from music_assistant.models.music_provider import MusicProvider

from .api import NpoLuisterApi
from .auth import NpoTokens, favorite_now, get_favorites, refresh_tokens, set_favorites
from .constants import (
    BROWSE_CATEGORIES,
    BROWSE_POPULAR,
    BROWSE_RADIO,
    BROWSE_RADIO_TRANSLATION,
    CATEGORY_PODCASTS_LIMIT,
    CONF_ACCESS_TOKEN,
    CONF_DISPLAY_NAME,
    CONF_PSEUDO_ID,
    CONF_REFRESH_TOKEN,
    CONF_TOKEN_EXPIRY,
    EPISODES_PAGE_SIZE,
    PODCAST_URN_PREFIX,
    PODCASTS_BATCH_SIZE,
    STREAM_DELAY_SECONDS,
    STREAM_METADATA_UPDATE_INTERVAL,
)
from .parsers import (
    NPO_TIMEZONE,
    PodcastRef,
    now_playing,
    parse_datetime,
    parse_episode,
    parse_podcast,
    parse_radio,
    podcast_image_url,
)

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType

SUPPORTED_FEATURES = {
    ProviderFeature.BROWSE,
    ProviderFeature.SEARCH,
}
# without a linked account there is no library, and a sync of an empty one would remove
# the podcasts a former account followed
ACCOUNT_FEATURES = {
    ProviderFeature.LIBRARY_PODCASTS,
    ProviderFeature.LIBRARY_PODCASTS_EDIT,
}
# refresh the access token this long before NPO lets it expire
TOKEN_MARGIN_SECONDS = 60
REFRESH_RETRY_SECONDS = 60


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize the provider for one settings entry."""
    features = set(SUPPORTED_FEATURES)
    if mass.config.get_provider_setup_value(config.instance_id, CONF_REFRESH_TOKEN):
        features |= ACCOUNT_FEATURES
    return NpoLuisterProvider(mass, manifest, config, features)


class NpoLuisterProvider(MusicProvider):
    """The podcasts and live radio of NPO Luister, the followed podcasts of an NPO-id as library."""

    _api: NpoLuisterApi
    _refresh_lock: asyncio.Lock
    _refresh_retry_at: float
    _account_error: Exception | None

    async def handle_async_init(self) -> None:
        """Set up the client of the catalogue."""
        self._api = NpoLuisterApi(self.mass.http_session)
        self._refresh_lock = asyncio.Lock()
        self._refresh_retry_at = 0.0
        self._account_error = None

    @property
    def is_streaming_provider(self) -> bool:
        """Return True: the catalogue is more than the followed podcasts."""
        return True

    @property
    def max_concurrent_streams(self) -> None:
        """Allow any number of streams: none of them needs an account."""
        return None

    @property
    def supported_media_types(self) -> set[MediaType]:
        """Return what the provider serves, also without the library of an account."""
        return {MediaType.PODCAST, MediaType.RADIO}

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return the options of the provider: only who is signed in."""
        display_name = str(self.get_setup_value(CONF_DISPLAY_NAME) or "")
        signed_in = bool(self.get_setup_value(CONF_REFRESH_TOKEN))
        return (
            ConfigEntry(
                key="signed_in_as",
                type=ConfigEntryType.LABEL,
                translation_params=[display_name or "NPO-id"],
                hidden=not signed_in,
            ),
            ConfigEntry(
                key="not_signed_in",
                type=ConfigEntryType.LABEL,
                hidden=signed_in,
            ),
        )

    @use_cache(3600 * 24)
    async def search(
        self, search_query: str, media_types: list[MediaType], limit: int = 5
    ) -> SearchResults:
        """
        Return the podcasts and the radio stations that match the search query.

        :param search_query: The text to search for.
        :param media_types: The media types to include.
        :param limit: The maximum number of items per media type.
        """
        results = SearchResults()
        if MediaType.RADIO in media_types:
            words = search_query.casefold().split()
            results.radio = [
                radio
                for radio in await self._radios()
                if words and all(word in radio.name.casefold() for word in words)
            ][:limit]
        if MediaType.PODCAST in media_types:
            podcast_ids = await self._api.search_podcast_ids(search_query, limit)
            podcasts = {str(data["id"]): data for data in await self._api.get_podcasts(podcast_ids)}
            # in the order of the search, best match first
            results.podcasts = [
                parse_podcast(self.domain, self.instance_id, podcasts[podcast_id])
                for podcast_id in podcast_ids
                if podcast_id in podcasts
            ]
        return results

    async def browse(self, path: str) -> Sequence[MediaItemType | ItemMapping | BrowseFolder]:
        """
        Browse the radio stations, the popular podcasts and the podcasts by category.

        :param path: The path to browse, such as ``<instance>://categories/misdaad``.
        """
        base, _, subpath = path.partition("://")
        parts = [part for part in subpath.split("/") if part]
        if not parts:
            return [
                self._folder(f"{base}://{BROWSE_RADIO}", BROWSE_RADIO, BROWSE_RADIO_TRANSLATION),
                self._folder(f"{base}://{BROWSE_POPULAR}", BROWSE_POPULAR),
                self._folder(f"{base}://{BROWSE_CATEGORIES}", BROWSE_CATEGORIES),
            ]
        if parts[0] == BROWSE_RADIO:
            return await self._radios()
        if parts[0] == BROWSE_POPULAR:
            return await self._popular_podcasts()
        if parts[0] == BROWSE_CATEGORIES:
            if len(parts) > 1:
                return await self._category_podcasts(parts[1])
            return [
                BrowseFolder(
                    item_id=category["slug"],
                    provider=self.instance_id,
                    path=f"{base}://{BROWSE_CATEGORIES}/{category['slug']}",
                    name=category["name"],
                )
                for category in await self._categories()
            ]
        return []

    async def get_radio(self, prov_radio_id: str) -> Radio:
        """
        Return the radio station with the given slug.

        :param prov_radio_id: The slug of the station on NPO Luister.
        """
        for radio in await self._radios():
            if radio.item_id == prov_radio_id:
                return radio
        raise MediaNotFoundError(f"NPO Luister has no radio station {prov_radio_id}")

    @use_cache(3600 * 24)
    async def get_podcast(self, prov_podcast_id: str) -> Podcast:
        """
        Return the podcast with the given id.

        :param prov_podcast_id: The id of the podcast on NPO Luister.
        """
        data = await self._podcast_data(prov_podcast_id)
        return parse_podcast(self.domain, self.instance_id, data)

    async def get_podcast_episodes(self, prov_podcast_id: str) -> AsyncGenerator[PodcastEpisode]:
        """
        Return the episodes of a podcast.

        :param prov_podcast_id: The id of the podcast on NPO Luister.
        """
        podcast = await self._podcast_data(prov_podcast_id)
        episodes: list[dict[str, Any]] = []
        page = 1
        while True:
            # ranking by date needs every page in, so they come in large pages
            batch, has_more = await self._api.get_episodes_page(
                str(podcast["slug"]), page, EPISODES_PAGE_SIZE
            )
            episodes += batch
            if not has_more or not batch:
                break
            page += 1
        positions = rank_episodes_by_date(
            [parse_datetime(episode.get("published_at")) for episode in episodes]
        )
        ref = PodcastRef(
            prov_podcast_id, str(podcast.get("name") or ""), podcast_image_url(podcast)
        )
        for position, episode in zip(positions, episodes, strict=True):
            yield parse_episode(self.domain, self.instance_id, episode, ref, position)

    @use_cache(3600 * 24)
    async def get_podcast_episode(self, prov_episode_id: str) -> PodcastEpisode:
        """
        Return the podcast episode with the given id.

        :param prov_episode_id: The id of the episode on NPO Luister.
        """
        data = await self._api.get_episode(prov_episode_id)
        podcast = data.get("podcast_feeds") or {}
        ref = PodcastRef(
            str(podcast.get("id") or ""), str(podcast.get("name") or ""), podcast_image_url(podcast)
        )
        return parse_episode(self.domain, self.instance_id, data, ref, 0)

    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """
        Return how the server gets the audio of a station or an episode.

        A station is a live HLS stream, an episode an MP3 file NPO serves openly.

        :param item_id: The slug of the station or the id of the episode on NPO Luister.
        :param media_type: The media type, a radio station or a podcast episode.
        """
        if media_type == MediaType.RADIO:
            # not cached: the address carries a token that lasts a day
            return StreamDetails(
                provider=self.instance_id,
                item_id=item_id,
                audio_format=AudioFormat(content_type=ContentType.AAC, channels=2),
                media_type=MediaType.RADIO,
                stream_type=StreamType.HLS,
                path=await self._api.get_stream_url(item_id),
                can_seek=False,
                allow_seek=False,
                stream_metadata=StreamMetadata(title=(await self.get_radio(item_id)).name),
                stream_metadata_update_callback=self._update_stream_metadata,
                stream_metadata_update_interval=STREAM_METADATA_UPDATE_INTERVAL,
            )
        if media_type != MediaType.PODCAST_EPISODE:
            raise UnplayableMediaError(f"NPO Luister cannot play a {media_type}")
        data = await self._api.get_episode(item_id)
        if not (url := data.get("url")):
            raise MediaNotFoundError(f"NPO Luister has no audio for episode {item_id}")
        return StreamDetails(
            provider=self.instance_id,
            item_id=item_id,
            audio_format=AudioFormat(content_type=ContentType.MP3),
            media_type=MediaType.PODCAST_EPISODE,
            stream_type=StreamType.HTTP,
            path=str(url),
            allow_seek=True,
            can_seek=True,
        )

    async def get_library_podcasts(self) -> AsyncGenerator[Podcast]:
        """Return the podcasts the linked NPO-id follows."""
        if not self.get_setup_value(CONF_REFRESH_TOKEN):
            return
        # raising when the account cannot be reached keeps the sync from dropping the podcasts
        access_token, pseudo_id = await self._get_account()
        favorites = await get_favorites(self.mass.http_session, access_token, pseudo_id)
        podcast_ids = [
            item["contentId"].removeprefix(PODCAST_URN_PREFIX)
            for item in favorites
            if item["contentId"].startswith(PODCAST_URN_PREFIX)
        ]
        self.logger.debug("The NPO-id follows %s podcasts", len(podcast_ids))
        for start in range(0, len(podcast_ids), PODCASTS_BATCH_SIZE):
            batch = podcast_ids[start : start + PODCASTS_BATCH_SIZE]
            found = {str(data["id"]): data for data in await self._api.get_podcasts(batch)}
            for podcast_id in batch:
                if podcast_id not in found:
                    # NPO no longer offers it; it stays followed in the account
                    err = MediaNotFoundError(f"NPO Luister has no podcast {podcast_id}")
                    self.logger.debug("Skipping followed podcast %s: %s", podcast_id, err)
                    self.report_skipped_sync_item(MediaType.PODCAST, podcast_id, err)
                    continue
                yield parse_podcast(self.domain, self.instance_id, found[podcast_id])

    async def library_add(self, item: MediaItemType) -> bool:
        """
        Follow a podcast with the linked NPO-id.

        :param item: The podcast to follow.
        """
        if item.media_type != MediaType.PODCAST:
            return await super().library_add(item)
        if not self.get_setup_value(CONF_REFRESH_TOKEN):
            return False
        content_id = f"{PODCAST_URN_PREFIX}{item.item_id}"
        access_token, pseudo_id = await self._get_account()
        favorites = await get_favorites(self.mass.http_session, access_token, pseudo_id)
        if any(favorite["contentId"] == content_id for favorite in favorites):
            return True
        # the apps list the newest first
        favorites.insert(0, favorite_now(content_id))
        await set_favorites(self.mass.http_session, access_token, pseudo_id, favorites)
        return True

    async def library_remove(self, prov_item_id: str, media_type: MediaType) -> bool:
        """
        Unfollow a podcast with the linked NPO-id.

        :param prov_item_id: The id of the podcast on NPO Luister.
        :param media_type: The media type, a podcast.
        """
        if media_type != MediaType.PODCAST:
            return await super().library_remove(prov_item_id, media_type)
        if not self.get_setup_value(CONF_REFRESH_TOKEN):
            return False
        content_id = f"{PODCAST_URN_PREFIX}{prov_item_id}"
        access_token, pseudo_id = await self._get_account()
        favorites = await get_favorites(self.mass.http_session, access_token, pseudo_id)
        remaining = [favorite for favorite in favorites if favorite["contentId"] != content_id]
        if len(remaining) != len(favorites):
            await set_favorites(self.mass.http_session, access_token, pseudo_id, remaining)
        return True

    async def _update_stream_metadata(
        self, stream_details: StreamDetails, elapsed_time: int
    ) -> None:
        """
        Show what the station plays: the track, else the programme on air.

        :param stream_details: The stream details of the station.
        :param elapsed_time: The seconds the stream has played.
        """
        slug = stream_details.item_id
        # what the listener hears now went out on air a little earlier
        at = datetime.now(UTC).astimezone(NPO_TIMEZONE) - timedelta(seconds=STREAM_DELAY_SECONDS)
        try:
            station = await self.get_radio(slug)
            track = await self._now_playing(slug)
            broadcasts = await self._broadcasts(slug, at.date().isoformat())
        except (
            MediaNotFoundError,
            ResourceTemporarilyUnavailable,
            aiohttp.ClientError,
            TimeoutError,
            RuntimeError,
        ) as err:
            self.logger.debug("Could not update what plays on %s: %s", slug, err)
            return
        stream_details.stream_metadata = now_playing(station.name, track, broadcasts, at)

    @use_cache(3600 * 24, allow_expired_cache=True)
    async def _radios(self) -> list[Radio]:
        """Return the radio stations of NPO Luister, with their logos."""
        stations = await self._api.get_stations()
        if not stations:
            # raising keeps an empty answer out of the cache
            raise ResourceTemporarilyUnavailable("NPO Luister lists no radio stations")
        logos = {
            website: await self._station_logo(website)
            for website in dict.fromkeys(station["url"] for station in stations)
        }
        return [
            parse_radio(self.domain, self.instance_id, station, logos[station["url"]])
            for station in stations
        ]

    # a station without a logo is asked again, as the failure may pass
    @use_cache(3600 * 24 * 7, cache_none=False)
    async def _station_logo(self, website: str) -> str | None:
        """
        Return the logo of a station, from its website.

        :param website: The website of the station.
        """
        try:
            return await self._api.get_station_logo(website)
        except (aiohttp.ClientError, TimeoutError, ResourceTemporarilyUnavailable) as err:
            self.logger.debug("No logo from %s: %s", website, err)
            return None

    @use_cache(STREAM_METADATA_UPDATE_INTERVAL)
    async def _now_playing(self, slug: str) -> dict[str, Any] | None:
        """
        Return the track a station played last.

        :param slug: The slug of the station.
        """
        return await self._api.get_now_playing(slug)

    @use_cache(600)
    async def _broadcasts(self, slug: str, date: str) -> list[dict[str, Any]]:
        """
        Return the programmes of a station on a day.

        :param slug: The slug of the station.
        :param date: The day in Dutch time.
        """
        return await self._api.get_broadcasts(slug, date)

    @use_cache(3600 * 6)
    async def _popular_podcasts(self) -> list[Podcast]:
        """Return the most popular podcasts of NPO Luister."""
        return [
            parse_podcast(self.domain, self.instance_id, data)
            for data in await self._api.get_popular_podcasts()
        ]

    @use_cache(3600 * 24 * 7)
    async def _categories(self) -> list[dict[str, str]]:
        """Return the podcast categories of NPO Luister."""
        return await self._api.get_categories()

    @use_cache(3600 * 24)
    async def _category_podcasts(self, slug: str) -> list[Podcast]:
        """
        Return the podcasts of a category, most popular first.

        :param slug: The slug of the category.
        """
        return [
            parse_podcast(self.domain, self.instance_id, data)
            for data in await self._api.get_category_podcasts(slug, CATEGORY_PODCASTS_LIMIT)
        ]

    @use_cache(3600 * 24)
    async def _podcast_data(self, podcast_id: str) -> dict[str, Any]:
        """
        Return the feed of a podcast as NPO gives it.

        :param podcast_id: The id of the podcast on NPO Luister.
        :raises MediaNotFoundError: When NPO does not know the podcast.
        """
        podcasts = await self._api.get_podcasts([podcast_id])
        if not podcasts:
            raise MediaNotFoundError(f"NPO Luister has no podcast {podcast_id}")
        return podcasts[0]

    def _folder(self, path: str, key: str, translation_key: str | None = None) -> BrowseFolder:
        """Return a browse folder whose name the frontend translates."""
        return BrowseFolder(
            item_id=key,
            provider=self.instance_id,
            path=path,
            name=key.capitalize(),
            translation_key=translation_key or key,
        )

    async def _get_account(self) -> tuple[str, str]:
        """
        Return a valid access token and the pseudo id of the linked NPO-id.

        :raises LoginFailed: When NPO no longer accepts the login.
        :raises ResourceTemporarilyUnavailable: When the account cannot be reached right now.
        """
        if not self._token_expired():
            return self._account()
        async with self._refresh_lock:
            # callers waiting here use the token the first one refreshed
            if not self._token_expired():
                return self._account()
            if isinstance(self._account_error, LoginFailed):
                raise self._account_error
            if time.monotonic() < self._refresh_retry_at:
                raise ResourceTemporarilyUnavailable(
                    "The NPO-id cannot be reached right now", backoff_time=REFRESH_RETRY_SECONDS
                )
            try:
                tokens = await refresh_tokens(
                    self.mass.http_session, str(self.get_setup_value(CONF_REFRESH_TOKEN))
                )
            except LoginFailed as err:
                self.logger.warning(
                    "NPO no longer accepts the login, please sign in with your NPO-id again "
                    "in the settings of this provider: %s",
                    err,
                )
                # retrying a rejected token cannot succeed, so the account rests until then
                self._refresh_retry_at = math.inf
                self._account_error = err
                raise
            except (ResourceTemporarilyUnavailable, aiohttp.ClientError, TimeoutError) as err:
                backoff = getattr(err, "backoff_time", 0) or REFRESH_RETRY_SECONDS
                self._refresh_retry_at = time.monotonic() + backoff
                raise ResourceTemporarilyUnavailable(
                    f"Could not refresh the NPO login: {err}", backoff_time=backoff
                ) from err
            self._store_tokens(tokens)
            return self._account()

    def _account(self) -> tuple[str, str]:
        """Return the stored access token and pseudo id."""
        return (
            str(self.get_setup_value(CONF_ACCESS_TOKEN)),
            str(self.get_setup_value(CONF_PSEUDO_ID)),
        )

    def _token_expired(self) -> bool:
        """Return True when there is no access token that is still valid for a while."""
        if not self.get_setup_value(CONF_ACCESS_TOKEN) or not self.get_setup_value(CONF_PSEUDO_ID):
            return True
        expiry = float(str(self.get_setup_value(CONF_TOKEN_EXPIRY) or 0))
        return time.time() > expiry - TOKEN_MARGIN_SECONDS

    def _store_tokens(self, tokens: NpoTokens) -> None:
        """Keep the new tokens; NPO accepts only the newest refresh token."""
        self._update_setup_data(CONF_REFRESH_TOKEN, tokens.refresh_token)
        self._update_setup_data(CONF_ACCESS_TOKEN, tokens.access_token)
        self._update_setup_data(CONF_TOKEN_EXPIRY, str(tokens.expires_at))
        self._update_setup_data(CONF_PSEUDO_ID, tokens.pseudo_id)
        if tokens.display_name:
            self._update_setup_data(CONF_DISPLAY_NAME, tokens.display_name)
        self._account_error = None
        self._refresh_retry_at = 0.0
        self.logger.debug("Refreshed the NPO login")
