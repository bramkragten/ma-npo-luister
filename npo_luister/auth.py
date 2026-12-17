"""
NPO-id login and the followed podcasts of an NPO Luister account.

NPO only takes passwords on its own login page, so the account is linked with the device
login of the NPO Luister app for cars: the user confirms a short code on id.npo.nl/koppel
and NPO hands out an access token and a refresh token. NPO replaces the refresh token on
every refresh, so the newest one must be kept.

The podcasts an account follows live in NPO's profile service, as one list that the NPO
Luister apps read and write as a whole. NPO keeps no listening progress in the account:
the apps keep it on the phone, so Music Assistant keeps its own.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from music_assistant_models.errors import LoginFailed, ResourceTemporarilyUnavailable

from music_assistant.helpers.datetime import utc
from music_assistant.helpers.throttle_retry import ThrottlerManager, parse_retry_after

from .constants import (
    CLIENT_ID,
    DEVICE_AUTHORIZATION_URL,
    FAVORITES_URL,
    HEADERS,
    REQUEST_TIMEOUT,
    SCOPE,
    TOKEN_URL,
)

if TYPE_CHECKING:
    from aiohttp import ClientSession

MIN_POLL_INTERVAL = 3
MAX_POLL_INTERVAL = 60
SLOW_DOWN_SECONDS = 5
BACKOFF_SECONDS = 60
# the token errors that mean the login is gone; anything else may pass
REJECTED_TOKEN_ERRORS = ("invalid_grant", "invalid_client", "unauthorized_client")

# shared by all instances, as they all talk to the same NPO services
THROTTLER = ThrottlerManager(rate_limit=5, period=1)


@dataclass(frozen=True)
class NpoTokens:
    """The tokens and account details of a linked NPO-id."""

    access_token: str
    refresh_token: str
    pseudo_id: str
    display_name: str
    expires_at: float


async def request_device_code(session: ClientSession) -> dict[str, Any]:
    """
    Request a new device login code from NPO.

    The result holds the ``user_code`` to show, the ``verification_uri`` and
    ``verification_uri_complete`` to open, the ``device_code`` to poll with and the code's
    lifetime (``expires_in``) in seconds.

    :param session: The aiohttp session to use.
    :raises LoginFailed: When NPO does not hand out a usable code.
    """
    async with (
        THROTTLER.acquire(),
        session.post(
            DEVICE_AUTHORIZATION_URL,
            data={"client_id": CLIENT_ID, "scope": SCOPE},
            headers=HEADERS,
            timeout=REQUEST_TIMEOUT,
        ) as response,
    ):
        data = _json_or_none(await response.text())
    if not isinstance(data, dict) or not all(
        data.get(key) for key in ("device_code", "user_code", "verification_uri")
    ):
        raise LoginFailed("NPO did not return a device login code")
    return data


async def poll_device_token(session: ClientSession, device: dict[str, Any]) -> NpoTokens:
    """
    Poll NPO until the user confirmed the device login code, returning the tokens.

    Polls indefinitely at the advised interval; the caller bounds the wait.

    :param session: The aiohttp session to use.
    :param device: The device login code from :func:`request_device_code`.
    :raises LoginFailed: When NPO rejects or the user denies the login.
    """
    interval = max(int(device.get("interval") or 5), MIN_POLL_INTERVAL)
    wait = interval
    while True:
        await asyncio.sleep(wait)
        async with (
            THROTTLER.acquire(),
            session.post(
                TOKEN_URL,
                data={
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                    "device_code": str(device["device_code"]),
                    "client_id": CLIENT_ID,
                },
                headers=HEADERS,
                timeout=REQUEST_TIMEOUT,
            ) as response,
        ):
            status = response.status
            data = _json_or_none(await response.text())
            retry_after = parse_retry_after(response.headers.get("Retry-After"))
        wait = interval
        if status == 429 or status >= 500:
            # a passing server error must not end a login the user may be confirming
            wait = retry_after or min(interval * 4, MAX_POLL_INTERVAL)
            continue
        error = data.get("error") if isinstance(data, dict) else None
        if error == "authorization_pending":
            continue
        if error == "slow_down":
            interval = min(interval + SLOW_DOWN_SECONDS, MAX_POLL_INTERVAL)
            wait = interval
            continue
        if error or not isinstance(data, dict):
            raise LoginFailed(f"NPO device login failed: {error or f'HTTP {status}'}")
        return _tokens_from(data, None)


async def refresh_tokens(session: ClientSession, refresh_token: str) -> NpoTokens:
    """
    Exchange the refresh token for a new access token and refresh token.

    :param session: The aiohttp session to use.
    :param refresh_token: The current refresh token of the linked account.
    :raises LoginFailed: When NPO no longer accepts the refresh token.
    :raises ResourceTemporarilyUnavailable: When NPO failed for a passing reason.
    """
    async with (
        THROTTLER.acquire(),
        session.post(
            TOKEN_URL,
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": CLIENT_ID,
            },
            headers=HEADERS,
            timeout=REQUEST_TIMEOUT,
        ) as response,
    ):
        status = response.status
        data = _json_or_none(await response.text())
        retry_after = response.headers.get("Retry-After")
    if status == 200 and isinstance(data, dict) and data.get("access_token"):
        return _tokens_from(data, refresh_token)
    error = str(data.get("error") or "") if isinstance(data, dict) else ""
    if error in REJECTED_TOKEN_ERRORS:
        raise LoginFailed(f"NPO no longer accepts the login: {error}")
    raise _temporary_error(
        f"Refreshing the NPO login failed: {error or f'HTTP {status}'}", retry_after
    )


async def get_favorites(
    session: ClientSession, access_token: str, pseudo_id: str
) -> list[dict[str, str]]:
    """
    Return the followed items of the account, newest first, as NPO lists them.

    Each item has a ``contentId`` (an urn such as ``urn:npo:podcast:feed:644``) and a
    ``createdAt`` timestamp. An account that never followed anything has an empty list.

    :param session: The aiohttp session to use.
    :param access_token: The access token of the linked account.
    :param pseudo_id: The pseudo id of the linked account.
    """
    data = await _profile_request(session, "GET", access_token, pseudo_id)
    if data is None:
        return []
    return [
        {"createdAt": str(item.get("createdAt") or ""), "contentId": str(item["contentId"])}
        for item in data.get("value") or []
        if isinstance(item, dict) and item.get("contentId")
    ]


async def set_favorites(
    session: ClientSession,
    access_token: str,
    pseudo_id: str,
    favorites: list[dict[str, str]],
) -> None:
    """
    Store the followed items of the account, replacing the whole list as the apps do.

    :param session: The aiohttp session to use.
    :param access_token: The access token of the linked account.
    :param pseudo_id: The pseudo id of the linked account.
    :param favorites: The followed items, newest first.
    """
    body = {"value": favorites, "schemaVersion": 1}
    await _profile_request(session, "PUT", access_token, pseudo_id, json=body)


def favorite_now(content_id: str) -> dict[str, str]:
    """
    Return a new entry for the followed items, as the apps write it.

    :param content_id: The urn of the followed item.
    """
    created_at = utc().replace(microsecond=0).isoformat().replace("+00:00", "Z")
    return {"createdAt": created_at, "contentId": content_id}


async def _profile_request(
    session: ClientSession,
    method: str,
    access_token: str,
    pseudo_id: str,
    **kwargs: Any,
) -> dict[str, Any] | None:
    """Send a throttled request for the followed items, returning the reply or None on 404."""
    url = FAVORITES_URL.format(pseudo_id=pseudo_id)
    headers = {**HEADERS, "Authorization": f"Bearer {access_token}", "Accept": "application/json"}
    async with (
        THROTTLER.acquire(),
        session.request(
            method, url, headers=headers, timeout=REQUEST_TIMEOUT, **kwargs
        ) as response,
    ):
        status = response.status
        data = _json_or_none(await response.text())
        retry_after = response.headers.get("Retry-After")
    if status in (401, 403):
        raise LoginFailed(f"NPO rejected the account token (HTTP {status})")
    if status == 404 and method == "GET":
        return None
    if status == 429 or status >= 500:
        raise _temporary_error(f"The NPO profile service failed (HTTP {status})", retry_after)
    if status >= 400:
        raise RuntimeError(f"The NPO profile service refused the request (HTTP {status})")
    return data if isinstance(data, dict) else {}


def _tokens_from(data: dict[str, Any], previous_refresh_token: str | None) -> NpoTokens:
    """Build the account tokens from a token reply, reading the account from its claims."""
    access_token = str(data.get("access_token") or "")
    refresh_token = str(data.get("refresh_token") or previous_refresh_token or "")
    if not access_token or not refresh_token:
        raise LoginFailed("NPO returned no usable tokens")
    claims = _jwt_claims(str(data.get("id_token") or "")) or _jwt_claims(access_token)
    pseudo_id = str(claims.get("sub") or "")
    if not pseudo_id:
        raise LoginFailed("NPO returned a token without account id")
    expires_in = float(data.get("expires_in") or 0)
    return NpoTokens(
        access_token=access_token,
        refresh_token=refresh_token,
        pseudo_id=pseudo_id,
        display_name=str(claims.get("display_name") or ""),
        expires_at=time.time() + expires_in,
    )


def _jwt_claims(token: str) -> dict[str, Any]:
    """Return the claims of a JWT without checking its signature, empty when unreadable."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except IndexError, ValueError:
        return {}
    return claims if isinstance(claims, dict) else {}


def _json_or_none(text: str) -> Any:
    """Parse a JSON reply, None when it is no JSON (e.g. an HTML error page)."""
    try:
        return json.loads(text)
    except ValueError:
        return None


def _temporary_error(message: str, retry_after: str | None) -> ResourceTemporarilyUnavailable:
    """Hold back further requests as long as NPO asked, returning the error to raise."""
    wait = parse_retry_after(retry_after) or BACKOFF_SECONDS
    THROTTLER.set_cooldown(wait)
    return ResourceTemporarilyUnavailable(message, backoff_time=wait)
