"""
Setup flow of the NPO Luister provider.

Signing in with an NPO-id is optional: the catalogue plays without one, the account adds
the podcasts it follows as the library. NPO only takes passwords on its own login page, so
the account is linked with a device login: the user confirms a short code on id.npo.nl and
the flow polls until NPO hands out the tokens. A code that expires before it was confirmed
is replaced and the step shown again, until the time for signing in ran out.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ConfigEntryType
from music_assistant_models.errors import LoginFailed

from music_assistant.models.setup_flow import SetupFlowError, StepExpiredError

from .auth import NpoTokens, poll_device_token, request_device_code
from .constants import (
    CONF_ACCESS_TOKEN,
    CONF_DISPLAY_NAME,
    CONF_PSEUDO_ID,
    CONF_REFRESH_TOKEN,
    CONF_SIGN_IN,
    CONF_TOKEN_EXPIRY,
)

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigValueType

    from music_assistant.models.setup_flow import SetupSession

AUTHORIZATION_TIMEOUT = 15 * 60.0


async def run_setup(session: SetupSession) -> None:
    """
    Run the setup flow: optionally link an NPO-id, then create the provider.

    :param session: The setup session driving the flow.
    """
    errors: dict[str, str | SetupFlowError] | None = None
    # a new setup offers the sign in, a reconfigure shows what is set now
    signed_in = (
        bool(session.context.setup_data.get(CONF_REFRESH_TOKEN))
        if session.context.kind == "reconfigure"
        else True
    )
    while True:
        values = await session.form(
            [
                ConfigEntry(
                    key=CONF_SIGN_IN,
                    type=ConfigEntryType.BOOLEAN,
                    required=False,
                    default_value=signed_in,
                )
            ],
            step_id="user",
            errors=errors,
        )
        collected: dict[str, ConfigValueType] = {
            CONF_REFRESH_TOKEN: None,
            CONF_ACCESS_TOKEN: None,
            CONF_TOKEN_EXPIRY: None,
            CONF_PSEUDO_ID: None,
            CONF_DISPLAY_NAME: None,
        }
        if values[CONF_SIGN_IN]:
            try:
                tokens = await _device_login(session)
            except LoginFailed as err:
                session.mass.logger.warning("NPO-id login failed: %s", err)
                errors = {
                    "base": SetupFlowError(
                        "Signing in with your NPO-id failed. Please try again.",
                        translation_key="login_failed",
                    )
                }
                continue
            collected.update(
                {
                    CONF_REFRESH_TOKEN: tokens.refresh_token,
                    CONF_ACCESS_TOKEN: tokens.access_token,
                    CONF_TOKEN_EXPIRY: str(tokens.expires_at),
                    CONF_PSEUDO_ID: tokens.pseudo_id,
                    CONF_DISPLAY_NAME: tokens.display_name,
                }
            )
        try:
            await session.finish(collected)
        except SetupFlowError as err:
            errors = {"base": err}
        else:
            return


async def _device_login(session: SetupSession) -> NpoTokens:
    """
    Show a device login code until the user confirmed one, returning the account tokens.

    :param session: The setup session driving the flow.
    :raises StepExpiredError: When the user did not sign in within AUTHORIZATION_TIMEOUT.
    """
    http_session = session.mass.http_session
    deadline = time.monotonic() + AUTHORIZATION_TIMEOUT
    while (remaining := deadline - time.monotonic()) > 0:
        device = await request_device_code(http_session)
        user_code = str(device["user_code"])
        url = str(device.get("verification_uri_complete") or device["verification_uri"])
        remaining = deadline - time.monotonic()
        try:
            return await session.external_until(
                poll_device_token(http_session, device),
                url=url,
                step_id="device_login",
                expires_in=max(0.0, min(float(device.get("expires_in") or 300), remaining)),
                copy_text=user_code,
                translation_params=[user_code],
            )
        except StepExpiredError:
            continue
    raise StepExpiredError
