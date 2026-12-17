"""
Tests of the provider, loaded by a real server.

The tests marked ``live`` ask NPO itself and run only with ``NPO_LUISTER_LIVE=1``. The
account test also needs ``NPO_LUISTER_TOKEN_FILE``: a JSON file with the ``refresh_token``
of a linked NPO-id. NPO replaces the refresh token on every use, so the test writes the
newest one back to that file.
"""

import asyncio
import json
import os
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from music_assistant_models.enums import FlowStepType, MediaType, ProviderFeature, ProviderTier
from music_assistant_models.media_items import BrowseFolder, Podcast, PodcastEpisode, Radio

from music_assistant.mass import MusicAssistant
from music_assistant.models.music_provider import MusicProvider
from npo_luister import auth
from npo_luister.constants import CONF_REFRESH_TOKEN
from npo_luister.parsers import (
    PodcastRef,
    now_playing,
    parse_chapters,
    parse_datetime,
    parse_duration,
    parse_episode,
    parse_podcast,
    parse_radio,
)
from tests import DOMAIN

LIVE = pytest.mark.skipif(not os.environ.get("NPO_LUISTER_LIVE"), reason="asks NPO itself")
TOKEN_FILE = os.environ.get("NPO_LUISTER_TOKEN_FILE")
# a podcast with a few episodes that stays online: Cold Cases Ontrafeld
TEST_PODCAST_ID = "1407"
# a podcast the account test follows and unfollows again: De Dag
FOLLOW_PODCAST_ID = "123"

PODCAST = {
    "id": "644",
    "name": "Lang verhaal kort",
    "slug": "lang-verhaal-kort",
    "urn": "urn:npo:podcast:feed:644",
    "thumb_url": "https://podcast.npo.nl/data/thumb/lvk.500.jpg",
    "clean_thumb_url": "https://podcast.npo.nl/data/clean-thumb/lvk.500.jpg",
    "description_html": "<p>Elke werkdag 1 onderwerp.</p>",
    "core_broadcasters": [{"name": "NOS"}],
    "podcast_subcategories": [{"name": "Actualiteiten", "slug": "actualiteiten"}],
    "links": [{"url": "https://npo.nl/luister/podcasts/644-lang-verhaal-kort"}],
}
EPISODE = {
    "id": "149664",
    "name": "#1495 - Schoonmakers staken",
    "image_url": "",
    "thumb_url": "",
    "url": "https://podcast.npo.nl/file/lang-verhaal-kort/149664/a.mp3",
    "related_url": "https://npo.nl/luister/podcasts/644-lang-verhaal-kort/149664",
    "description_html": "<p>Vieze toiletten</p>",
    "duration": "00:04:22",
    "published_at": "2026-12-17 17:18:00",
    "chapters": '[{"start":0,"title":"Intro"},{"start":33,"title":"Waarom staken ze?"}]',
}


def test_parse_duration() -> None:
    """NPO's durations become seconds."""
    assert parse_duration("00:04:22") == 262
    assert parse_duration("1:02:03") == 3723
    assert parse_duration(95) == 95
    assert parse_duration(None) == 0
    assert parse_duration("onbekend") == 0


def test_parse_datetime() -> None:
    """NPO's times are Dutch time."""
    parsed = parse_datetime("2026-12-17 17:18:00")
    assert parsed is not None
    assert parsed.utcoffset() is not None
    assert parsed.isoformat() == "2026-12-17T17:18:00+01:00"
    assert parse_datetime("") is None
    assert parse_datetime("gisteren") is None


def test_parse_chapters() -> None:
    """Chapters end where the next one starts, the last one at the end of the episode."""
    chapters = parse_chapters(EPISODE["chapters"], 262)
    assert [(c.position, c.name, c.start, c.end) for c in chapters] == [
        (1, "Intro", 0.0, 33.0),
        (2, "Waarom staken ze?", 33.0, 262.0),
    ]
    assert parse_chapters("geen json", 10) == []
    assert parse_chapters(None, 10) == []


def test_parse_podcast_and_episode() -> None:
    """A podcast and an episode keep their ids, names and images; the audio stays out."""
    podcast = parse_podcast(DOMAIN, f"{DOMAIN}--test", PODCAST)
    assert podcast.item_id == "644"
    assert podcast.publisher == "NOS"
    assert podcast.metadata.genres == {"Actualiteiten"}
    assert podcast.image is not None
    assert "clean-thumb" in podcast.image.path

    podcast_ref = PodcastRef("644", "Lang verhaal kort", "https://img/p.jpg")
    episode = parse_episode(DOMAIN, f"{DOMAIN}--test", EPISODE, podcast_ref, 7)
    assert episode.item_id == "149664"
    assert episode.duration == 262
    assert episode.position == 7
    assert episode.podcast.item_id == "644"
    # the podcast's image stands in for an episode without one
    assert episode.image is not None
    assert episode.image.path == "https://img/p.jpg"
    # Music Assistant keeps the progress itself
    assert episode.fully_played is None
    assert episode.resume_position_ms is None
    # the address of the audio stays in the stream details
    assert str(EPISODE["url"]) not in json.dumps(episode.to_dict())


STATION = {"slug": "npo-radio-2", "name": "NPO Radio 2", "url": "https://www.nporadio2.nl/"}
TRACK: dict[str, Any] = {
    "from": "2026-12-17 20:50:15",
    "until": "2026-12-17 20:54:16",
    "artist": "Sam Fender Ft. Olivia Dean",
    "song": "Rein Me In",
    "radio_tracks": {"cover_url": "https://npo-artistdb.b-cdn.net/images/ReinMeIn2.png"},
}
BROADCASTS: list[dict[str, Any]] = [
    {
        "from": "2026-12-17 20:00:00",
        "until": "2026-12-17 22:00:00",
        "name": "Met Morad",
        "radio_photo_assets": {"url": "https://img/morad.jpg"},
        "radio_presenters": [{"name": "Morad El Ouakili"}],
    },
    {
        "from": "2026-12-17 22:00:00",
        "until": "2026-12-18 00:00:00",
        "name": "Tims Avondslot",
        "radio_photo_assets": None,
        "radio_presenters": [],
    },
]


def test_parse_radio() -> None:
    """A station keeps its slug, name, logo and website."""
    radio = parse_radio(DOMAIN, f"{DOMAIN}--test", STATION, "https://www.nporadio2.nl/logo.png")
    assert radio.item_id == "npo-radio-2"
    assert radio.name == "NPO Radio 2"
    assert radio.image is not None
    assert radio.image.path == "https://www.nporadio2.nl/logo.png"
    assert parse_radio(DOMAIN, f"{DOMAIN}--test", STATION, None).image is None


def test_now_playing() -> None:
    """A track while it plays, else the programme on air, else the station."""
    during_track = parse_datetime("2026-12-17 20:52:00")
    assert during_track is not None
    metadata = now_playing("NPO Radio 2", TRACK, BROADCASTS, during_track)
    assert (metadata.title, metadata.artist) == ("Rein Me In", "Sam Fender Ft. Olivia Dean")
    assert metadata.image_url == "https://npo-artistdb.b-cdn.net/images/ReinMeIn2.png"

    after_track = parse_datetime("2026-12-17 20:55:00")
    assert after_track is not None
    metadata = now_playing("NPO Radio 2", TRACK, BROADCASTS, after_track)
    assert (metadata.title, metadata.artist) == ("Met Morad", "Morad El Ouakili")
    assert metadata.image_url == "https://img/morad.jpg"

    late = parse_datetime("2026-12-17 23:30:00")
    assert late is not None
    metadata = now_playing("NPO Radio 2", TRACK, BROADCASTS, late)
    assert (metadata.title, metadata.artist, metadata.image_url) == ("Tims Avondslot", None, None)

    night = parse_datetime("2026-12-18 03:00:00")
    assert night is not None
    assert now_playing("NPO Radio 2", None, BROADCASTS, night).title == "NPO Radio 2"


async def test_provider_loads(mass: MusicAssistant) -> None:
    """The server loads the provider from this repository as a community provider."""
    assert mass.get_provider_manifest(DOMAIN).tier == ProviderTier.COMMUNITY


async def _setup_without_account(mass: MusicAssistant) -> MusicProvider:
    """Add the provider without signing in, returning it."""
    step = await mass.config.setup_provider(DOMAIN)
    assert step.type == FlowStepType.FORM
    step = await mass.config.submit_setup_flow(step.flow_id, {"sign_in": False})
    assert step.type == FlowStepType.FINISH
    assert step.result is not None
    provider = mass.get_provider(step.result["instance_id"])
    assert isinstance(provider, MusicProvider)
    return provider


async def test_setup_without_account(mass: MusicAssistant) -> None:
    """Without an account the provider has no library."""
    provider = await _setup_without_account(mass)
    assert ProviderFeature.SEARCH in provider.supported_features
    assert ProviderFeature.LIBRARY_PODCASTS not in provider.supported_features
    assert [podcast async for podcast in provider.get_library_podcasts()] == []


@LIVE
async def test_live_catalogue(mass: MusicAssistant) -> None:
    """Search, browse, list the episodes of a podcast and get the audio of one."""
    provider = await _setup_without_account(mass)

    result = await provider.search("cold cases ontrafeld", [MediaType.PODCAST], limit=5)
    assert result.podcasts
    assert result.podcasts[0].item_id == TEST_PODCAST_ID

    root = await provider.browse(f"{provider.instance_id}://")
    assert [item.item_id for item in root] == ["radio", "popular", "categories"]
    popular = await provider.browse(f"{provider.instance_id}://popular")
    assert len(popular) >= 10
    assert all(isinstance(item, Podcast) for item in popular)
    categories = await provider.browse(f"{provider.instance_id}://categories")
    assert any(isinstance(item, BrowseFolder) and item.item_id == "misdaad" for item in categories)
    crime = await provider.browse(f"{provider.instance_id}://categories/misdaad")
    assert len(crime) >= 10

    podcast = await provider.get_podcast(TEST_PODCAST_ID)
    assert podcast.name == "Cold Cases Ontrafeld"
    episodes = [episode async for episode in provider.get_podcast_episodes(TEST_PODCAST_ID)]
    assert episodes
    assert sorted(episode.position for episode in episodes) == list(range(1, len(episodes) + 1))
    newest = max(episodes, key=lambda episode: episode.position)
    assert isinstance(newest, PodcastEpisode)

    episode = await provider.get_podcast_episode(newest.item_id)
    assert episode.name == newest.name
    assert episode.podcast.item_id == TEST_PODCAST_ID

    details = await provider.get_stream_details(newest.item_id, MediaType.PODCAST_EPISODE)
    assert isinstance(details.path, str)
    assert details.path.startswith("https://podcast.npo.nl/")
    async with mass.http_session.get(details.path, headers={"Range": "bytes=0-1023"}) as resp:
        assert resp.status in (200, 206)
        assert resp.headers["Content-Type"].startswith("audio/")


@LIVE
async def test_live_radio(mass: MusicAssistant) -> None:
    """List the stations with their logos, find one, get its stream and what it plays."""
    provider = await _setup_without_account(mass)

    stations = await provider.browse(f"{provider.instance_id}://radio")
    assert len(stations) >= 10
    assert all(isinstance(item, Radio) for item in stations)
    by_slug = {item.item_id: item for item in stations}
    radio2 = by_slug["npo-radio-2"]
    assert radio2.name == "NPO Radio 2"
    assert radio2.image is not None
    # a station on the NPO portal gets no logo instead of the one of the portal
    assert by_slug["npo-politiek-nieuws"].image is None
    # a station whose page does not exist gets the logo of its family from the home page
    assert by_slug["npo-funx-arab"].image is not None

    result = await provider.search("radio 2", [MediaType.RADIO], limit=5)
    assert [radio.item_id for radio in result.radio] == ["npo-radio-2"]
    assert (await provider.get_radio("npo-radio-2")).name == "NPO Radio 2"

    details = await provider.get_stream_details("npo-radio-2", MediaType.RADIO)
    assert isinstance(details.path, str)
    async with mass.http_session.get(details.path) as resp:
        assert resp.status == 200
        assert (await resp.text()).startswith("#EXTM3U")
    assert details.stream_metadata_update_callback is not None
    await details.stream_metadata_update_callback(details, 0)
    assert details.stream_metadata is not None
    assert details.stream_metadata.title


@pytest.fixture
async def refresh_token() -> AsyncGenerator[dict[str, Any]]:
    """Give the account test the stored refresh token, and keep the newest one afterwards."""
    if not TOKEN_FILE:
        pytest.skip("NPO_LUISTER_TOKEN_FILE is not set")
    path = Path(TOKEN_FILE)
    stored = json.loads(path.read_text())
    yield stored
    path.write_text(json.dumps(stored))


@LIVE
async def test_live_account(mass: MusicAssistant, refresh_token: dict[str, Any]) -> None:
    """Sign in, list the followed podcasts, follow and unfollow one, refresh the login."""

    async def no_device_code(_session: Any) -> dict[str, Any]:
        return {"device_code": "x", "user_code": "123", "verification_uri": "https://id.npo.nl"}

    async def confirm(session: Any, _device: dict[str, Any]) -> auth.NpoTokens:
        # the login the user confirms, here from the stored refresh token
        tokens = await auth.refresh_tokens(session, refresh_token["refresh_token"])
        refresh_token["refresh_token"] = tokens.refresh_token
        return tokens

    # the server loads the provider as a package of its own
    flow = "music_assistant.providers.npo_luister.setup_flow"
    with (
        patch(f"{flow}.request_device_code", no_device_code),
        patch(f"{flow}.poll_device_token", confirm),
    ):
        step = await mass.config.setup_provider(DOMAIN)
        await mass.config.submit_setup_flow(step.flow_id, {"sign_in": True})
        # the flow finishes by itself once the login is confirmed
        provider = None
        for _ in range(100):
            if provider := mass.get_provider(DOMAIN):
                break
            await asyncio.sleep(0.1)
    assert isinstance(provider, MusicProvider)
    assert ProviderFeature.LIBRARY_PODCASTS_EDIT in provider.supported_features

    async def library_ids() -> list[str]:
        return [podcast.item_id async for podcast in provider.get_library_podcasts()]

    before = await library_ids()
    assert before, "the test account follows no podcasts"
    followed_before = FOLLOW_PODCAST_ID in before
    if followed_before:
        pytest.skip("the test account already follows the podcast this test follows")
    try:
        podcast = await provider.get_podcast(FOLLOW_PODCAST_ID)
        assert await provider.library_add(podcast)
        after_add = await library_ids()
        assert after_add[0] == FOLLOW_PODCAST_ID
        assert after_add[1:] == before
    finally:
        assert await provider.library_remove(FOLLOW_PODCAST_ID, MediaType.PODCAST)
        refresh_token["refresh_token"] = provider.get_setup_value(CONF_REFRESH_TOKEN)
    assert await library_ids() == before

    # an expired access token is refreshed, and the new refresh token kept
    old_refresh = provider.get_setup_value(CONF_REFRESH_TOKEN)
    provider._update_setup_data("token_expiry", "0")  # noqa: SLF001 - expire the token now
    assert await library_ids() == before
    new_refresh = provider.get_setup_value(CONF_REFRESH_TOKEN)
    assert new_refresh
    assert new_refresh != old_refresh
    refresh_token["refresh_token"] = new_refresh
