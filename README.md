# NPO Luister for Music Assistant

A community provider for [Music Assistant](https://music-assistant.io) that plays the live radio
and the podcasts of [NPO Luister](https://npo.nl/luister), the audio app of the Dutch public
broadcaster (NPO).

Unofficial: this provider is not made or endorsed by NPO.

## What it does

- **Live radio**: the 20 stations of NPO Luister, from NPO Radio 1, 2, 3FM, Klassiek and 5 to
  Sterren NL, Blend, Campus and the FunX stations. While a station plays, Music Assistant shows
  the track on air with its cover, or else the programme and its presenters.
- **Search** the stations and the podcasts of NPO Luister.
- **Browse** the stations, the popular podcasts and the podcasts per category.
- **Play** the episodes, with their chapters, and seek in them.
- **Follow podcasts** with your NPO-id (optional): the podcasts you follow in the NPO Luister app
  are your podcast library in Music Assistant, and following or unfollowing a podcast in Music
  Assistant changes that list in your account too, so the app shows it as well.

### Listening progress

NPO keeps no listening progress in your account: the NPO Luister app keeps it on the phone. Music
Assistant keeps its own progress per user, so an episode continues where you left off in Music
Assistant, on any player, but the app on your phone does not know about it.

## Setup

Install it from the community catalog in the Marketplace of Music Assistant, then add
**NPO Luister** under Settings > Music sources.

Signing in is optional. When you choose to sign in, Music Assistant shows a code and a button that
opens `id.npo.nl/koppel` with the code filled in. Sign in there with your NPO-id and confirm; the
setup continues by itself. To sign out or use another NPO-id, reconfigure the provider.

## How it works

The provider uses the same services as the NPO Luister app:

- the catalogue, the programme guide and the tracks on air come from the GraphQL API of the
  app, which needs no account;
- episodes are MP3 files that NPO serves openly;
- a station plays from the live HLS stream (AAC, without DRM) the NPO player gives for it; the
  address carries a token, so it is asked for every time a station starts;
- the logo of a station is the home screen icon of its website, so stations on the NPO portal,
  which shows the logo of the portal, have none;
- signing in uses the device login of NPO-id (the one of the NPO Luister app for cars), and the
  followed podcasts are read and written in NPO's profile service, as the apps do.

These are not public APIs. NPO can change them at any time, which may break the provider until it
is updated. All requests go to NPO only, through a throttler, and repeated questions come from the
cache of Music Assistant.

## Development

The repository follows the
[community provider template](https://github.com/music-assistant/community-provider-template).
With [uv](https://docs.astral.sh/uv/) and Python 3.14:

```sh
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check .
uv run mypy
uv run codespell
```

The tests marked live ask NPO itself and run only with `NPO_LUISTER_LIVE=1`. The account test also
needs `NPO_LUISTER_TOKEN_FILE`, a JSON file with the `refresh_token` of a linked NPO-id; NPO
replaces that token on every use, so the test writes the newest one back.

## Licence

[Apache License 2.0](LICENSE). NPO and NPO Luister are trademarks of the Nederlandse Publieke
Omroep.
