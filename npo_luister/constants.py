"""Constants of the NPO Luister provider."""

from __future__ import annotations

from typing import Final

from aiohttp import ClientTimeout

# the catalogue of NPO Luister: the GraphQL API of its Android app, open without an account
GRAPHQL_URL: Final = "https://android-luister.api.nporadio.nl/graphql"
PLATFORM: Final = "npo-luister"

# NPO-id, with the device login of the NPO Luister app for cars
NPO_ID_URL: Final = "https://id.npo.nl"
DEVICE_AUTHORIZATION_URL: Final = f"{NPO_ID_URL}/connect/deviceauthorization"
TOKEN_URL: Final = f"{NPO_ID_URL}/connect/token"
CLIENT_ID: Final = "npoluister-app-android-automotive-production"
# the profile site of NPO Luister, where the apps keep the followed podcasts
PROFILE_SITE_ID: Final = "2953db0e-c196-422f-a933-5f486d6a5654"
SCOPE: Final = f"openid offline_access own-profile:{PROFILE_SITE_ID}"
FAVORITES_URL: Final = (
    "https://profiel-api.npo.nl/profiles/{pseudo_id}/sites/"
    f"{PROFILE_SITE_ID}/entries/audio-favorites"
)
PODCAST_URN_PREFIX: Final = "urn:npo:podcast:feed:"

# the live radio: the token url of a station gives a player token, which the stream-link
# service of the NPO player turns into an HLS stream without DRM
STREAM_LINK_URL: Final = "https://prod.npoplayer.nl/stream-link"
STREAM_PROFILE: Final = "hls"
# the website of a station, when it is on the NPO portal, shows the logo of the portal
PORTAL_HOSTS: Final = frozenset({"npo.nl", "www.npo.nl"})
# what plays reaches the listener this long after NPO lists it: the stream runs some
# seconds behind and Music Assistant starts it about 25 seconds before the live edge
STREAM_DELAY_SECONDS: Final = 30
STREAM_METADATA_UPDATE_INTERVAL: Final = 10

HEADERS: Final = {"User-Agent": "Music Assistant"}
REQUEST_TIMEOUT: Final = ClientTimeout(total=30)

# setup data keys
CONF_REFRESH_TOKEN: Final = "refresh_token"  # noqa: S105 - a config key
CONF_ACCESS_TOKEN: Final = "access_token"  # noqa: S105 - a config key
CONF_TOKEN_EXPIRY: Final = "token_expiry"  # noqa: S105 - a config key
CONF_PSEUDO_ID: Final = "pseudo_id"
CONF_DISPLAY_NAME: Final = "display_name"
CONF_SIGN_IN: Final = "sign_in"

# browse folders
BROWSE_RADIO: Final = "radio"
BROWSE_RADIO_TRANSLATION: Final = "radio_stations"
BROWSE_POPULAR: Final = "popular"
BROWSE_CATEGORIES: Final = "categories"

# NPO sends up to this many episodes in one answer; a long running daily show has 1500
EPISODES_PAGE_SIZE: Final = 500
# the largest category had 150 podcasts in December 2026
CATEGORY_PODCASTS_LIMIT: Final = 300
# podcasts asked for at once by id, as when the followed podcasts are synced
PODCASTS_BATCH_SIZE: Final = 50
