"""Config flow for ADT Control.

Login, then - because HA is a new device to ADT Control - a one-time code by SMS (or
email), then HA trusts itself as a device so later logins skip the code. Reauth runs
the same steps, so a lost trust is fixed the same way.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
import voluptuous as vol

from . import create_client
from .api import (
    AdtAuthError,
    AdtCommandError,
    AdtControlClient,
    AdtError,
    TwoFactorType,
)
from .const import (
    CONF_SYSTEM_ID,
    CONF_TRUST_COOKIE,
    DOMAIN,
    LOGGER,
    TRUSTED_DEVICE_NAME,
)

CONF_CODE = "code"

USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USERNAME): TextSelector(
            TextSelectorConfig(type=TextSelectorType.TEXT, autocomplete="username")
        ),
        vol.Required(CONF_PASSWORD): TextSelector(
            TextSelectorConfig(
                type=TextSelectorType.PASSWORD, autocomplete="current-password"
            )
        ),
    }
)
PASSWORD_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_PASSWORD): TextSelector(
            TextSelectorConfig(
                type=TextSelectorType.PASSWORD, autocomplete="current-password"
            )
        ),
    }
)
CODE_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_CODE): TextSelector(
            TextSelectorConfig(type=TextSelectorType.TEXT, autocomplete="one-time-code")
        ),
    }
)


class AdtControlConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for ADT Control."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize."""
        self._client: AdtControlClient | None = None
        self._username = ""
        self._password = ""
        self._method = TwoFactorType.SMS
        self._trust_cookie: str | None = None
        self._systems: dict[str, str] = {}
        # Set once the code is accepted, so a retry after a later failure (trust,
        # system list) does not ask for, or re-check, the same code.
        self._verified = False
        self._trusted = False

    def _drop_client(self) -> None:
        if self._client is not None:
            self._client.session.detach()
            self._client = None

    def async_remove(self) -> None:
        """Release the session if the flow is abandoned."""
        self._drop_client()

    async def _start_login(self, trust_cookie: str | None) -> dict[str, str]:
        """Log in, and send a code if 2FA is needed.

        On "code_sent" self._client stays set for the code step; on any other error it
        is released at once, since that step cannot reuse it.
        """
        self._drop_client()
        self._verified = False
        self._trusted = False
        self._client = create_client(
            self.hass, self._username, self._password, trust_cookie, auto_cleanup=False
        )
        try:
            info = await self._client.login()
            if info.device_trusted or not info.enabled:
                # Trusted already, or an account without 2FA: straight to the systems.
                self._systems = await self._client.get_systems()
                # Read after the call above, which may have logged in again.
                self._trust_cookie = self._client.trust_cookie
                return {}
            if info.enabled & TwoFactorType.SMS:
                self._method = TwoFactorType.SMS
            elif info.enabled & TwoFactorType.EMAIL:
                self._method = TwoFactorType.EMAIL
            else:
                errors = {"base": "unsupported_2fa"}
            if info.enabled & (TwoFactorType.SMS | TwoFactorType.EMAIL):
                await self._client.send_two_factor_code(self._method)
                return {"base": "code_sent"}
        except AdtAuthError:
            errors = {"base": "invalid_auth"}
        except AdtError:
            errors = {"base": "cannot_connect"}
        except Exception:
            LOGGER.exception("Unexpected error logging in to ADT Control")
            errors = {"base": "unknown"}
        self._drop_client()
        return errors

    async def _after_login(self, errors: dict[str, str]) -> ConfigFlowResult | None:
        """Route after _start_login: to the code step, or on to finishing."""
        if errors == {"base": "code_sent"}:
            return await self.async_step_two_factor()
        if errors:
            return None
        return await self._finish()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the ADT Control login."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._username = user_input[CONF_USERNAME].strip()
            self._password = user_input[CONF_PASSWORD]
            await self.async_set_unique_id(self._username.lower())
            self._abort_if_unique_id_configured()
            errors = await self._start_login(None)
            if (result := await self._after_login(errors)) is not None:
                return result
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(USER_SCHEMA, user_input),
            errors=errors,
        )

    async def async_step_two_factor(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the one-time code ADT Control just sent."""
        assert self._client is not None
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                if not self._verified:
                    await self._client.verify_two_factor_code(
                        user_input[CONF_CODE].strip(), self._method
                    )
                    self._verified = True
                if not self._trusted:
                    await self._client.trust_device(TRUSTED_DEVICE_NAME)
                    self._trusted = True
                self._systems = await self._client.get_systems()
                # Read after the list: that call may have logged in again.
                self._trust_cookie = self._client.trust_cookie
            except AdtCommandError:
                if not self._verified:
                    errors["base"] = "invalid_code"
                else:
                    return self._interrupted()
            except AdtError as err:
                # Once the code is used, only a system-list outage on a trusted session
                # is worth retrying; anything else needs a new code.
                if self._verified and (
                    not self._trusted or isinstance(err, AdtAuthError)
                ):
                    return self._interrupted()
                errors["base"] = "cannot_connect"
            except Exception:
                LOGGER.exception("Unexpected error finishing ADT Control 2FA")
                if self._verified:
                    return self._interrupted()
                errors["base"] = "unknown"
            else:
                return await self._finish()
        return self.async_show_form(
            step_id="two_factor",
            data_schema=CODE_SCHEMA,
            description_placeholders={
                "method": "text message"
                if self._method is TwoFactorType.SMS
                else "email"
            },
            errors=errors,
        )

    def _interrupted(self) -> ConfigFlowResult:
        """The code was accepted but trusting the device failed: start again."""
        self._drop_client()
        return self.async_abort(reason="two_factor_interrupted")

    async def async_step_system(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick the system when the login has more than one."""
        if user_input is not None:
            return await self._finish(user_input[CONF_SYSTEM_ID])
        return self.async_show_form(
            step_id="system",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_SYSTEM_ID): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                {"value": sid, "label": name}
                                for sid, name in self._systems.items()
                            ]
                        )
                    )
                }
            ),
        )

    async def _finish(self, system_id: str | None = None) -> ConfigFlowResult:
        data = {
            CONF_USERNAME: self._username,
            CONF_PASSWORD: self._password,
            CONF_TRUST_COOKIE: self._trust_cookie,
        }
        if self.source == "reauth":
            self._drop_client()
            entry = self._get_reauth_entry()
            if entry.data[CONF_SYSTEM_ID] not in self._systems:
                return self.async_abort(reason="system_missing")
            return self.async_update_reload_and_abort(entry, data_updates=data)
        if system_id is None:
            if not self._systems:
                self._drop_client()
                return self.async_abort(reason="no_systems")
            if len(self._systems) > 1:
                # The picker needs no session; everything to save is already held.
                self._drop_client()
                return await self.async_step_system()
            system_id = next(iter(self._systems))
        self._drop_client()
        return self.async_create_entry(
            title=self._systems.get(system_id, self._username),
            data={**data, CONF_SYSTEM_ID: system_id},
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start reauthentication: password refused or HA no longer trusted."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the password again, then send a new code if needed."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            self._username = entry.data[CONF_USERNAME]
            self._password = user_input[CONF_PASSWORD]
            errors = await self._start_login(entry.data.get(CONF_TRUST_COOKIE))
            if (result := await self._after_login(errors)) is not None:
                return result
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=PASSWORD_SCHEMA,
            description_placeholders={"username": entry.data[CONF_USERNAME]},
            errors=errors,
        )
