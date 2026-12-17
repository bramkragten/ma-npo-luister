"""
The catalogue of NPO Luister, from the GraphQL API of its Android app.

The API answers without an account. Every request goes through one throttler shared by
all instances, which holds back while NPO asks to wait.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin, urlparse

from aiohttp import ClientResponseError
from music_assistant_models.errors import (
    MediaNotFoundError,
    ResourceTemporarilyUnavailable,
    UnplayableMediaError,
)

from music_assistant.helpers.throttle_retry import ThrottlerManager, parse_retry_after

from .constants import (
    GRAPHQL_URL,
    HEADERS,
    PLATFORM,
    PORTAL_HOSTS,
    REQUEST_TIMEOUT,
    STREAM_LINK_URL,
    STREAM_PROFILE,
)

if TYPE_CHECKING:
    from aiohttp import ClientSession

BACKOFF_SECONDS = 60
THROTTLER = ThrottlerManager(rate_limit=5, period=1)

PODCAST_FIELDS = f"""
fragment podcast_fields on podcast_feeds {{
  id name slug urn
  thumb_url(size: 500) clean_thumb_url(size: 500)
  description_html order_type
  last_episode
  core_broadcasters {{ name }}
  podcast_subcategories(category: "{PLATFORM}") {{ name slug }}
  links(name: "site") {{ url }}
}}
"""

EPISODE_FIELDS = """
fragment episode_fields on podcast_episodes {
  id name image_url thumb_url(size: 500) url related_url
  description_html duration published_at chapters
}
"""

SEARCH_QUERY = """
query Search($query: String!, $types: [String]!, $limit: Int!) {
  core_search(query: $query, types: $types, limit: $limit, page: 1) {
    data { id type }
  }
}
"""

PODCASTS_BY_IDS_QUERY = (
    """
query PodcastsByIds($ids: String!) {
  podcast_feeds(ids: $ids, order_by: "id", order_direction: "asc") {
    data { ...podcast_fields }
  }
}
"""
    + PODCAST_FIELDS
)

POPULAR_PODCASTS_QUERY = (
    """
query PopularPodcasts {
  podcast_feeds(object_type: "feed", order_by: "popularity_rank", order_direction: "asc",
                page: 1, limit: 25) {
    data { ...podcast_fields }
  }
}
"""
    + PODCAST_FIELDS
)

CATEGORIES_QUERY = f"""
query Categories {{
  podcast_categories(slug: "{PLATFORM}") {{
    data {{ podcast_subcategories {{ name slug }} }}
  }}
}}
"""

CATEGORY_PODCASTS_QUERY = (
    """
query CategoryPodcasts($category: String!, $limit: Int!) {
  podcast_feeds(subcategory: $category, order_by: "popularity_rank", order_direction: "asc",
                page: 1, limit: $limit) {
    data { ...podcast_fields }
  }
}
"""
    + PODCAST_FIELDS
)

EPISODES_QUERY = (
    f"""
query Episodes($feed: String!, $page: Int!, $limit: Int!) {{
  podcast_episodes(feed: $feed, order_by: "published_at", order_direction: "desc",
                   page: $page, limit: $limit, platform: "{PLATFORM}") {{
    has_more_pages
    data {{ ...episode_fields }}
  }}
}}
"""
    + EPISODE_FIELDS
)

EPISODE_QUERY = (
    f"""
query Episode($id: String!) {{
  podcast_episodes(id: $id, platform: "{PLATFORM}") {{
    data {{
      ...episode_fields
      podcast_feeds {{ id name thumb_url(size: 500) clean_thumb_url(size: 500) }}
    }}
  }}
}}
"""
    + EPISODE_FIELDS
)

STATIONS_QUERY = """
query Stations {
  core_channels(has_live_audio: true) {
    data { slug name url }
  }
}
"""

LIVE_AUDIO_QUERY = """
query LiveAudio($channel: String!) {
  core_channels(slug: $channel) {
    data { live_audio { token_url } }
  }
}
"""

NOW_PLAYING_QUERY = """
query NowPlaying($channel: String!) {
  radio_track_plays(channel: $channel, order_by: "from", order_direction: "desc", limit: 1) {
    data { from until artist song radio_tracks { cover_url(size: MEDIUM) } }
  }
}
"""

BROADCASTS_QUERY = """
query Broadcasts($channel: String!, $date: String!) {
  core_channels(slug: $channel) {
    data {
      radio_broadcasts(date_range: $date) {
        from until name
        radio_photo_assets { url(width: 600, height: 600) }
        radio_presenters { name }
      }
    }
  }
}
"""

# the square logo a website offers for the home screen of a phone
TOUCH_ICON = re.compile(r'<link\b[^>]*\brel="apple-touch-icon"[^>]*>', re.IGNORECASE)
HREF = re.compile(r'\bhref="([^"]+)"', re.IGNORECASE)


class NpoLuisterApi:
    """Client for the catalogue of NPO Luister."""

    def __init__(self, session: ClientSession) -> None:
        """
        Initialize the client.

        :param session: The aiohttp session of the server.
        """
        self._session = session

    async def search_podcast_ids(self, query: str, limit: int) -> list[str]:
        """
        Return the ids of the podcasts that match a search query, best match first.

        :param query: The text to search for.
        :param limit: The maximum number of podcasts.
        """
        data = await self._query(
            SEARCH_QUERY, {"query": query, "types": ["Podcast"], "limit": limit}
        )
        return [
            str(item["id"])
            for item in (data.get("core_search") or {}).get("data") or []
            if item.get("type") == "Podcast" and item.get("id")
        ]

    async def get_podcasts(self, podcast_ids: list[str]) -> list[dict[str, Any]]:
        """
        Return the podcasts with the given ids, leaving out the ones NPO does not know.

        :param podcast_ids: The ids of the podcasts, at most a few dozen at once.
        """
        if not podcast_ids:
            return []
        data = await self._query(PODCASTS_BY_IDS_QUERY, {"ids": ",".join(podcast_ids)})
        return list((data.get("podcast_feeds") or {}).get("data") or [])

    async def get_popular_podcasts(self) -> list[dict[str, Any]]:
        """Return the most popular podcasts of NPO Luister."""
        data = await self._query(POPULAR_PODCASTS_QUERY, {})
        return list((data.get("podcast_feeds") or {}).get("data") or [])

    async def get_categories(self) -> list[dict[str, str]]:
        """Return the podcast categories of NPO Luister, each with a name and a slug."""
        data = await self._query(CATEGORIES_QUERY, {})
        groups = (data.get("podcast_categories") or {}).get("data") or []
        return [
            {"name": str(category["name"]), "slug": str(category["slug"])}
            for group in groups
            for category in group.get("podcast_subcategories") or []
            if category.get("slug") and category.get("name")
        ]

    async def get_category_podcasts(self, slug: str, limit: int) -> list[dict[str, Any]]:
        """
        Return the podcasts of a category, most popular first.

        :param slug: The slug of the category.
        :param limit: The maximum number of podcasts.
        """
        data = await self._query(CATEGORY_PODCASTS_QUERY, {"category": slug, "limit": limit})
        return list((data.get("podcast_feeds") or {}).get("data") or [])

    async def get_episodes_page(
        self, podcast_slug: str, page: int, limit: int
    ) -> tuple[list[dict[str, Any]], bool]:
        """
        Return one page of the episodes of a podcast, newest first, and if more follow.

        :param podcast_slug: The slug of the podcast.
        :param page: The page to return, starting at 1.
        :param limit: The number of episodes per page.
        """
        data = await self._query(
            EPISODES_QUERY, {"feed": podcast_slug, "page": page, "limit": limit}
        )
        episodes = data.get("podcast_episodes") or {}
        return list(episodes.get("data") or []), bool(episodes.get("has_more_pages"))

    async def get_episode(self, episode_id: str) -> dict[str, Any]:
        """
        Return an episode, with the id and name of its podcast.

        :param episode_id: The id of the episode.
        :raises MediaNotFoundError: When NPO does not know the episode.
        """
        data = await self._query(EPISODE_QUERY, {"id": episode_id})
        episodes = (data.get("podcast_episodes") or {}).get("data") or []
        if not episodes:
            raise MediaNotFoundError(f"NPO Luister has no episode {episode_id}")
        return dict(episodes[0])

    async def get_stations(self) -> list[dict[str, str]]:
        """Return the radio stations with live audio, each with a slug, a name and a website."""
        data = await self._query(STATIONS_QUERY, {})
        return [
            {
                "slug": str(station["slug"]),
                "name": str(station["name"]),
                "url": str(station.get("url") or ""),
            }
            for station in (data.get("core_channels") or {}).get("data") or []
            if station.get("slug") and station.get("name")
        ]

    async def get_stream_url(self, slug: str) -> str:
        """
        Return the address of the live stream of a station, an HLS playlist valid for a day.

        :param slug: The slug of the station.
        :raises MediaNotFoundError: When the station has no live audio.
        :raises UnplayableMediaError: When NPO gives no stream for it.
        """
        data = await self._query(LIVE_AUDIO_QUERY, {"channel": slug})
        stations = (data.get("core_channels") or {}).get("data") or []
        live_audio = (stations[0].get("live_audio") if stations else None) or {}
        if not (token_url := live_audio.get("token_url")):
            raise MediaNotFoundError(f"NPO Luister has no live audio for {slug}")
        token = await self._request("GET", str(token_url))
        if not isinstance(token, dict) or not (player_token := token.get("playerToken")):
            raise UnplayableMediaError(f"NPO gave no player token for {slug}")
        link = await self._request(
            "POST",
            STREAM_LINK_URL,
            json={"profileName": STREAM_PROFILE},
            headers={"Authorization": str(player_token)},
        )
        stream = (link.get("stream") if isinstance(link, dict) else None) or {}
        if not (stream_url := stream.get("streamURL")) or stream.get("drmType"):
            raise UnplayableMediaError(f"NPO gave no stream without DRM for {slug}")
        return str(stream_url)

    async def get_now_playing(self, slug: str) -> dict[str, Any] | None:
        """
        Return the track a station played last, with when it started and ended.

        :param slug: The slug of the station.
        """
        data = await self._query(NOW_PLAYING_QUERY, {"channel": slug})
        plays = (data.get("radio_track_plays") or {}).get("data") or []
        return dict(plays[0]) if plays else None

    async def get_broadcasts(self, slug: str, date: str) -> list[dict[str, Any]]:
        """
        Return the programmes of a station on a day.

        :param slug: The slug of the station.
        :param date: The day in Dutch time, such as ``2026-12-17``.
        """
        data = await self._query(BROADCASTS_QUERY, {"channel": slug, "date": date})
        stations = (data.get("core_channels") or {}).get("data") or []
        return list((stations[0].get("radio_broadcasts") if stations else None) or [])

    async def get_station_logo(self, website: str) -> str | None:
        """
        Return the logo of a station: the home screen icon of its website.

        The website of a station on the NPO portal gives the logo of the portal, so none.
        Some stations link a page that does not exist; the home page of the site has the logo
        of the station family then, such as FunX for its genre stations.

        :param website: The website of the station.
        """
        if not website or urlparse(website).hostname in PORTAL_HOSTS:
            return None
        home = urljoin(website, "/")
        for page_url in dict.fromkeys((website, home)):
            try:
                page = await self._request("GET", page_url, text=True)
            except ClientResponseError:
                continue
            if not isinstance(page, str) or not (link := TOUCH_ICON.search(page)):
                continue
            if href := HREF.search(link.group(0)):
                icon: str = href.group(1)
                return urljoin(page_url, icon.replace("&amp;", "&"))
        return None

    async def _query(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        """Send a GraphQL query, returning its data."""
        result = await self._request(
            "POST", GRAPHQL_URL, json={"query": query, "variables": variables}
        )
        if not isinstance(result, dict):
            raise TypeError("NPO Luister returned no data")
        if errors := result.get("errors"):
            messages = "; ".join(str(error.get("message")) for error in errors)
            raise RuntimeError(f"NPO Luister refused the query: {messages}")
        return dict(result.get("data") or {})

    async def _request(
        self,
        method: str,
        url: str,
        *,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        text: bool = False,
    ) -> Any:
        """
        Send a throttled request to NPO, returning the JSON or the text of the answer.

        :param method: The HTTP method.
        :param url: The address to ask.
        :param json: The JSON body to send.
        :param headers: Headers to send besides the usual ones.
        :param text: Return the answer as text instead of as JSON.
        """
        accept = "text/html" if text else "application/json"
        async with (
            THROTTLER.acquire(),
            self._session.request(
                method,
                url,
                json=json,
                headers={**HEADERS, "Accept": accept, **(headers or {})},
                timeout=REQUEST_TIMEOUT,
            ) as response,
        ):
            status = response.status
            if status == 429 or status >= 500:
                wait = parse_retry_after(response.headers.get("Retry-After")) or BACKOFF_SECONDS
                THROTTLER.set_cooldown(wait)
                raise ResourceTemporarilyUnavailable(
                    f"NPO Luister is not available (HTTP {status})", backoff_time=wait
                )
            response.raise_for_status()
            if text:
                return await response.text()
            return await response.json(content_type=None)
