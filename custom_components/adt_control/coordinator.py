"""Data coordinator for ADT Control."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import datetime

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    AdtAuthError,
    AdtCommandError,
    AdtCommandUnconfirmedError,
    AdtControlClient,
    AdtError,
    Partition,
    Sensor,
    System,
)
from .const import COMMAND_FOLLOW_UP_DELAYS, DOMAIN, LOGGER, SCAN_INTERVAL
from .websocket import PushListener, PushMessage


@dataclass
class AdtData:
    """One poll's worth of state."""

    partitions: dict[str, Partition] = field(default_factory=dict)
    sensors: dict[str, Sensor] = field(default_factory=dict)
    # When control.adt.com last answered a full read.
    confirmed_at: datetime | None = None


@dataclass
class AdtRuntimeData:
    """Runtime data stored on the config entry."""

    client: AdtControlClient
    coordinator: AdtCoordinator


type AdtConfigEntry = ConfigEntry[AdtRuntimeData]


class AdtCoordinator(DataUpdateCoordinator[AdtData]):
    """Polls one system and sends its commands; push messages trigger a refresh.

    A failed poll makes every entity unavailable at once. For an alarm, "unknown" is
    better than showing a state that may have changed during the outage.
    """

    config_entry: AdtConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: AdtConfigEntry,
        client: AdtControlClient,
        system: System,
    ) -> None:
        """Initialize."""
        super().__init__(
            hass,
            LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=SCAN_INTERVAL,
        )
        self.client = client
        self.system = system
        # Polls and commands take turns, so a poll that read the panel before a command
        # cannot finish after it and publish the older state.
        self._io_lock = asyncio.Lock()
        self._follow_ups: list[CALLBACK_TYPE] = []
        self.push = PushListener(client, self.async_handle_push, self._push_status)

    @callback
    def _push_status(self, _connected: bool) -> None:
        self.async_update_listeners()

    async def _async_update_data(self) -> AdtData:
        try:
            async with self._io_lock:
                partitions = {
                    pid: await self.client.get_partition(pid)
                    for pid in self.system.partition_ids
                }
                sensors = await self.client.get_sensors(self.system.sensor_ids)
        except AdtAuthError as err:
            # A refused password or a device that lost its trust. HA stops polling until
            # the user reauthenticates; the client will not post the password again.
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="invalid_auth"
            ) from err
        except AdtError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="update_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        return AdtData(
            partitions=partitions, sensors=sensors, confirmed_at=dt_util.utcnow()
        )

    async def async_handle_push(self, message: PushMessage) -> None:
        """A device changed: read it back over REST.

        The portal does the same - most of its websocket handlers just reload the
        model. The refresh debouncer runs the first one at once and folds a burst
        (door open then close) into one more read 10 s later.
        """
        LOGGER.debug("push for %s: event %s", message.device_id, message.event_type)
        await self.async_request_refresh()

    async def async_command(
        self, partition_id: str, command: Callable[[], Awaitable[Partition]]
    ) -> None:
        """Run an arm/disarm call, publish the partition it returns, then poll again.

        Raises unless the reply shows the panel took the command. When the outcome is
        unknown (timeout, unreadable reply) the follow-up polls still run, so HA shows
        what the panel actually did as soon as it can be read.
        """
        try:
            async with self._io_lock:
                partition = await command()
        except AdtAuthError as err:
            self.config_entry.async_start_reauth(self.hass)
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="invalid_auth"
            ) from err
        except AdtCommandError as err:
            self._schedule_follow_ups()
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_refused",
                translation_placeholders={"error": str(err)},
            ) from err
        except AdtCommandUnconfirmedError as err:
            self._schedule_follow_ups()
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_unconfirmed",
                translation_placeholders={"error": str(err)},
            ) from err
        except AdtError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="cannot_connect",
                translation_placeholders={"error": str(err)},
            ) from err

        if self.data is not None and self.last_update_success:
            self.async_set_updated_data(
                replace(
                    self.data,
                    # confirmed_at stays: it dates the last full read, and the zones
                    # were not read here.
                    partitions={**self.data.partitions, partition_id: partition},
                )
            )
        # After a failed poll the reply is not merged into the stale data (that would
        # mark the zones current again); the follow-up polls read everything afresh.
        self._schedule_follow_ups()

    @callback
    def _schedule_follow_ups(self) -> None:
        self._cancel_follow_ups()

        @callback
        def _poll(_now: object) -> None:
            # Entry-owned, so unloading the entry cancels it.
            self.config_entry.async_create_task(
                self.hass, self.async_request_refresh(), "adt_control follow-up poll"
            )

        self._follow_ups = [
            async_call_later(self.hass, delay, _poll)
            for delay in COMMAND_FOLLOW_UP_DELAYS
        ]

    @callback
    def _cancel_follow_ups(self) -> None:
        for cancel in self._follow_ups:
            cancel()
        self._follow_ups = []

    async def async_shutdown(self) -> None:
        """Cancel pending follow-up polls."""
        self._cancel_follow_ups()
        await super().async_shutdown()
