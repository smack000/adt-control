"""The ADT Control integration."""

from __future__ import annotations

import aiohttp
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .api import AdtAuthError, AdtControlClient, AdtError
from .const import CONF_SYSTEM_ID, CONF_TRUST_COOKIE, DOMAIN
from .coordinator import AdtConfigEntry, AdtCoordinator, AdtRuntimeData

PLATFORMS: list[Platform] = [
    Platform.ALARM_CONTROL_PANEL,
    Platform.BINARY_SENSOR,
    Platform.SENSOR,
]


def create_client(
    hass: HomeAssistant,
    username: str,
    password: str,
    trust_cookie: str | None = None,
    auto_cleanup: bool = True,
) -> AdtControlClient:
    """Create a client on its own session, so its cookies stay private.

    With ``auto_cleanup`` (entry setup) HA detaches the session when the entry unloads.
    Without it (config flow) the caller must call ``client.session.detach()``.
    """
    session = async_create_clientsession(
        hass, auto_cleanup=auto_cleanup, cookie_jar=aiohttp.CookieJar()
    )
    return AdtControlClient(session, username, password, trust_cookie)


async def async_setup_entry(hass: HomeAssistant, entry: AdtConfigEntry) -> bool:
    """Set up ADT Control from a config entry."""
    client = create_client(
        hass,
        entry.data[CONF_USERNAME],
        entry.data[CONF_PASSWORD],
        entry.data.get(CONF_TRUST_COOKIE),
    )

    @callback
    def _store_trust_cookie(value: str) -> None:
        # control.adt.com re-sets the cookie on every login; keep the newest.
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_TRUST_COOKIE: value}
        )

    client.on_trust_cookie = _store_trust_cookie

    try:
        # A device that lost its trust gets 409 on this call, which raises
        # AdtTwoFactorRequiredError (an AdtAuthError) and starts reauth. Accounts
        # without 2FA are never trusted and never get 409.
        await client.login()
        system = await client.get_system(entry.data[CONF_SYSTEM_ID])
    except AdtAuthError as err:
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN, translation_key="invalid_auth"
        ) from err
    except AdtError as err:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="cannot_connect",
            translation_placeholders={"error": str(err)},
        ) from err

    coordinator = AdtCoordinator(hass, entry, client, system)
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = AdtRuntimeData(client=client, coordinator=coordinator)
    # Entry-owned: unloading the entry cancels it.
    entry.async_create_background_task(hass, coordinator.push.run(), "adt_control push")

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: AdtConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
