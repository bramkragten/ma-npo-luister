"""Turn the answers of NPO Luister into Music Assistant media items."""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import datetime
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo

from music_assistant_models.enums import ContentType, ImageType, LinkType, MediaType
from music_assistant_models.media_items import (
    AudioFormat,
    ItemMapping,
    MediaItemChapter,
    MediaItemImage,
    MediaItemLink,
    Podcast,
    PodcastEpisode,
    ProviderMapping,
    Radio,
)
from music_assistant_models.streamdetails import StreamMetadata

from music_assistant.constants import DEFAULT_AUDIOBOOK_PODCAST_GENRE

# NPO gives its times without a zone, in Dutch time
NPO_TIMEZONE = ZoneInfo("Europe/Amsterdam")


class PodcastRef(NamedTuple):
    """The podcast of an episode: its id, its name and its image."""

    item_id: str
    name: str
    image: str | None


def parse_podcast(domain: str, instance_id: str, data: dict[str, Any]) -> Podcast:
    """
    Return a podcast from an NPO podcast feed.

    :param domain: The domain of the provider.
    :param instance_id: The instance id of the provider.
    :param data: The podcast feed, with the fields of ``podcast_fields``.
    """
    podcast_id = str(data["id"])
    broadcasters = [str(b["name"]) for b in data.get("core_broadcasters") or [] if b.get("name")]
    podcast = Podcast(
        item_id=podcast_id,
        provider=instance_id,
        name=str(data.get("name") or ""),
        publisher=", ".join(broadcasters) or None,
        provider_mappings={_mapping(domain, instance_id, podcast_id)},
    )
    podcast.metadata.description = data.get("description_html") or None
    podcast.metadata.genres = {
        str(category["name"])
        for category in data.get("podcast_subcategories") or []
        if category.get("name")
    } or {DEFAULT_AUDIOBOOK_PODCAST_GENRE}
    if image := podcast_image_url(data):
        podcast.metadata.add_image(_image(domain, image))
    podcast.metadata.links = {
        MediaItemLink(type=LinkType.WEBSITE, url=str(link["url"]))
        for link in data.get("links") or []
        if link.get("url")
    }
    return podcast


def parse_episode(
    domain: str,
    instance_id: str,
    data: dict[str, Any],
    podcast: PodcastRef,
    position: int,
) -> PodcastEpisode:
    """
    Return a podcast episode from an NPO episode.

    The address of the audio stays out of the episode; get_stream_details asks for it.

    :param domain: The domain of the provider.
    :param instance_id: The instance id of the provider.
    :param data: The episode, with the fields of ``episode_fields``.
    :param podcast: The podcast of the episode; its image shows when the episode has none.
    :param position: The position of the episode in its podcast, oldest first.
    """
    episode_id = str(data["id"])
    duration = parse_duration(data.get("duration"))
    episode = PodcastEpisode(
        item_id=episode_id,
        provider=instance_id,
        name=str(data.get("name") or ""),
        duration=duration,
        position=position,
        podcast=ItemMapping(
            item_id=podcast.item_id,
            provider=instance_id,
            name=podcast.name,
            media_type=MediaType.PODCAST,
        ),
        provider_mappings={
            _mapping(
                domain,
                instance_id,
                episode_id,
                AudioFormat(content_type=ContentType.MP3),
                str(data.get("related_url") or "") or None,
            )
        },
        # NPO keeps no progress in the account, so Music Assistant keeps its own
        fully_played=None,
        resume_position_ms=None,
    )
    episode.metadata.description = data.get("description_html") or None
    episode.metadata.release_date = parse_datetime(data.get("published_at"))
    if image := data.get("thumb_url") or data.get("image_url") or podcast.image:
        episode.metadata.add_image(_image(domain, str(image)))
    episode.metadata.chapters = parse_chapters(data.get("chapters"), duration) or None
    return episode


def parse_radio(domain: str, instance_id: str, station: dict[str, str], logo: str | None) -> Radio:
    """
    Return a radio station from an NPO channel with live audio.

    :param domain: The domain of the provider.
    :param instance_id: The instance id of the provider.
    :param station: The station, with its slug, name and website.
    :param logo: The address of the logo of the station, if it has one.
    """
    website = station.get("url") or None
    radio = Radio(
        item_id=station["slug"],
        provider=instance_id,
        name=station["name"],
        provider_mappings={
            _mapping(
                domain,
                instance_id,
                station["slug"],
                AudioFormat(content_type=ContentType.AAC, channels=2),
                website,
            )
        },
    )
    if logo:
        radio.metadata.add_image(_image(domain, logo))
    if website:
        radio.metadata.links = {MediaItemLink(type=LinkType.WEBSITE, url=website)}
    return radio


def now_playing(
    station_name: str,
    track: dict[str, Any] | None,
    broadcasts: Iterable[dict[str, Any]],
    at: datetime,
) -> StreamMetadata:
    """
    Return what a station plays at a time: a track, else the programme, else the station.

    :param station_name: The name of the station.
    :param track: The track the station played last, with when it started and ended.
    :param broadcasts: The programmes of the station that day.
    :param at: The time to look at.
    """
    programme = next(
        (
            item
            for item in broadcasts
            if _is_on_air(parse_datetime(item.get("from")), parse_datetime(item.get("until")), at)
        ),
        None,
    )
    picture = _programme_picture(programme)
    if track and _is_on_air(
        parse_datetime(track.get("from")), parse_datetime(track.get("until")), at
    ):
        cover = (track.get("radio_tracks") or {}).get("cover_url")
        return StreamMetadata(
            title=str(track.get("song") or ""),
            artist=str(track.get("artist") or "") or None,
            album=station_name,
            image_url=str(cover or "") or picture,
        )
    if programme:
        people = programme.get("radio_presenters") or []
        presenters = [
            str(presenter["name"])
            for presenter in ([people] if isinstance(people, dict) else people)
            if isinstance(presenter, dict) and presenter.get("name")
        ]
        return StreamMetadata(
            title=str(programme.get("name") or station_name),
            artist=", ".join(presenters) or None,
            album=station_name,
            image_url=picture,
        )
    return StreamMetadata(title=station_name)


def _is_on_air(start: datetime | None, end: datetime | None, at: datetime) -> bool:
    """Return True when the time falls between a start and an end."""
    return start is not None and end is not None and start <= at < end


def _programme_picture(programme: dict[str, Any] | None) -> str | None:
    """Return the picture of a programme, which NPO gives as one asset or as a list."""
    assets = (programme or {}).get("radio_photo_assets") or []
    for asset in [assets] if isinstance(assets, dict) else assets:
        if isinstance(asset, dict) and asset.get("url"):
            return str(asset["url"])
    return None


def podcast_image_url(data: dict[str, Any]) -> str | None:
    """
    Return the square image of a podcast, the one without text if it has one.

    :param data: The podcast feed.
    """
    return str(data.get("clean_thumb_url") or data.get("thumb_url") or "") or None


def parse_duration(value: Any) -> int:
    """
    Return a duration in seconds, from NPO's ``HH:MM:SS`` or a number of seconds.

    :param value: The duration as NPO gives it.
    """
    if value is None:
        return 0
    if isinstance(value, int | float):
        return int(value)
    seconds = 0
    try:
        for part in str(value).split(":"):
            seconds = seconds * 60 + int(float(part))
    except ValueError:
        return 0
    return seconds


def parse_datetime(value: Any) -> datetime | None:
    """
    Return a time NPO gives in Dutch time, such as ``2026-12-17 17:18:00``.

    :param value: The time as NPO gives it.
    """
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=NPO_TIMEZONE)


def parse_chapters(value: Any, duration: int) -> list[MediaItemChapter]:
    """
    Return the chapters of an episode, from NPO's JSON list of starts and titles.

    :param value: The chapters as NPO gives them, a JSON text.
    :param duration: The duration of the episode in seconds, the end of the last chapter.
    """
    if not value:
        return []
    try:
        raw = json.loads(value) if isinstance(value, str) else value
    except ValueError:
        return []
    if not isinstance(raw, list):
        return []
    starts = sorted(
        (float(item["start"]), str(item.get("title") or ""))
        for item in raw
        if isinstance(item, dict) and isinstance(item.get("start"), int | float)
    )
    chapters = []
    for index, (start, title) in enumerate(starts):
        end = starts[index + 1][0] if index + 1 < len(starts) else float(duration) or None
        chapters.append(
            MediaItemChapter(position=index + 1, name=title or str(index + 1), start=start, end=end)
        )
    return chapters


def _image(domain: str, url: str) -> MediaItemImage:
    """Return an image that players may load themselves."""
    return MediaItemImage(type=ImageType.THUMB, path=url, provider=domain, remotely_accessible=True)


def _mapping(
    domain: str,
    instance_id: str,
    item_id: str,
    audio_format: AudioFormat | None = None,
    url: str | None = None,
) -> ProviderMapping:
    """Return where an item lives on NPO Luister."""
    mapping = ProviderMapping(
        item_id=item_id, provider_domain=domain, provider_instance=instance_id
    )
    if audio_format:
        mapping.audio_format = audio_format
    if url:
        mapping.url = url
    return mapping
