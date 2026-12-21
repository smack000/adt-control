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
    PartitionState,
    Sensor,
    SensorState,
    SensorType,
    System,
)
from .const import (
    COMMAND_FOLLOW_UP_DELAYS,
    DOMAIN,
    EVENT_CLOSED,
    EVENT_OPENED,
    EVENT_OPENED_CLOSED,
    LOGGER,
    OPENED_CLOSED_PULSE,
    PUSHED_STATE_HOLD,
    PUSHED_STATE_READS,
    PUSHED_STATE_SETTLE,
    SCAN_INTERVAL,
)
from .websocket import PushListener, PushMessage

# Where a zone is left by each push event, ahead of a read that may lag.
_PUSHED_STATES: dict[int | None, SensorState] = {
    EVENT_OPENED: SensorState.OPEN,
    EVENT_CLOSED: SensorState.CLOSED,
    EVENT_OPENED_CLOSED: SensorState.CLOSED,
}


@dataclass
class AdtData:
    """One poll's worth of state."""

    partitions: dict[str, Partition] = field(default_factory=dict)
    sensors: dict[str, Sensor] = field(default_factory=dict)
    # When control.adt.com last answered a full read.
    confirmed_at: datetime | None = None


@dataclass(eq=False)
class _Hold:
    """A pushed open/closed state shown ahead of the reads, and its timers."""

    state: SensorState
    # loop.time() when the push arrived. A read that completes PUSHED_STATE_HOLD
    # seconds after it ends the hold, whatever it says.
    set_at: float
    timers: list[CALLBACK_TYPE] = field(default_factory=list)

    def cancel(self) -> None:
        """Cancel the pending reads and the expiry."""
        for cancel in self.timers:
            cancel()
        self.timers.clear()


@dataclass(eq=False)
class _InFlight:
    """One arm/disarm call that has not been answered yet."""

    target: PartitionState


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
        # Zones shown open for a moment after an OpenedClosed push, with the timer
        # that ends it.
        self._pulses: dict[str, CALLBACK_TYPE] = {}
        # Open/closed from an Opened/Closed push, shown until a read catches up with
        # it or the first read after it expires.
        self._pushed: dict[str, _Hold] = {}
        # Reads asked for by pushes and holds; see _request_read.
        self._read_task: asyncio.Task[None] | None = None
        self._read_again = False
        # Commands asked for and not yet answered, per partition, oldest first. Shown
        # as arming/disarming at once, before the command waits for the lock.
        self._in_flight: dict[str, list[_InFlight]] = {}
        self.push = PushListener(client, self.async_handle_push, self._push_status)

    @callback
    def _push_status(self, _connected: bool) -> None:
        self.async_update_listeners()

    async def _async_update_data(self) -> AdtData:
        try:
            async with self._io_lock:
                # Taken before the requests: only a hold already in place when the read
                # started can be ended by what the read returns.
                holds = dict(self._pushed)
                started = self.hass.loop.time()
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
        for sensor_id, hold in holds.items():
            if self._pushed.get(sensor_id) is not hold:
                continue  # replaced by a newer push meanwhile
            read = sensors.get(sensor_id)
            caught_up = (
                read is not None
                and read.state == hold.state
                # An earlier read can still return a state from before the push that
                # happens to match (open, shut, open again within the lag).
                and started - hold.set_at >= PUSHED_STATE_SETTLE
            )
            expired = self.hass.loop.time() - hold.set_at >= PUSHED_STATE_HOLD
            if caught_up or expired:
                # From here on the reads are believed again. An expired hold ends here,
                # on a fresh read, never on the stale one it was covering.
                hold.cancel()
                del self._pushed[sensor_id]
        return AdtData(
            partitions=partitions, sensors=sensors, confirmed_at=dt_util.utcnow()
        )

    async def async_handle_push(self, message: PushMessage) -> None:
        """A device changed: apply what the push says, then read it back over REST.

        The portal does the same - most of its websocket handlers just reload the
        model. The refresh debouncer runs the first one at once and folds a burst
        (door open then close) into reads that run one after another; see
        _request_read. The next push message is handled without waiting for them.
        """
        sensor_id, event = message.device_id, message.event_type
        LOGGER.debug("push for %s: event %s", sensor_id, event)
        state = _PUSHED_STATES.get(event) if message.is_device_event else None
        if state is not None and self._is_contact(sensor_id):
            self._set_pushed(sensor_id, state)
            if event == EVENT_OPENED_CLOSED:
                self._start_pulse(sensor_id)
            elif pulse := self._pulses.pop(sensor_id, None):
                # A newer Opened/Closed supersedes the brief open.
                pulse()
            # Once, after both are set: no off-then-on edge in between.
            self.async_update_listeners()
        self._request_read()

    @callback
    def _request_read(self) -> None:
        """Make sure a read starts after now; a burst of requests shares one.

        Not the refresh debouncer: it drops a request made while a read is running
        ("any call is good"), and that read may have started before the push.
        """
        self._read_again = True
        if self._read_task is None or self._read_task.done():
            # A background task, so unloading the entry cancels it.
            self._read_task = self.config_entry.async_create_background_task(
                self.hass, self._run_reads(), "adt_control push read"
            )

    async def _run_reads(self) -> None:
        while self._read_again:
            self._read_again = False
            await self.async_refresh()

    def _is_contact(self, sensor_id: str) -> bool:
        """Open/closed events only make sense for a door or window zone we know."""
        sensor = self.data.sensors.get(sensor_id) if self.data else None
        return sensor is not None and sensor.device_type == SensorType.CONTACT

    def is_pulsing(self, sensor_id: str) -> bool:
        """Whether the zone is in its brief open after an OpenedClosed push."""
        return sensor_id in self._pulses

    def pushed_state(self, sensor_id: str) -> SensorState | None:
        """Open/closed from a push that the reads have not caught up with yet."""
        hold = self._pushed.get(sensor_id)
        return hold.state if hold else None

    @callback
    def _set_pushed(self, sensor_id: str, state: SensorState) -> None:
        """Hold the state; the caller notifies listeners."""
        if old := self._pushed.pop(sensor_id, None):
            old.cancel()
        hold = _Hold(state, self.hass.loop.time())

        @callback
        def _read(_now: object) -> None:
            # At expiry too: the hold stays until this fresh read returns. Dropping it
            # here would show the stale read it was covering.
            self._request_read()

        hold.timers = [
            async_call_later(self.hass, delay, _read)
            for delay in (*PUSHED_STATE_READS, PUSHED_STATE_HOLD)
        ]
        self._pushed[sensor_id] = hold

    @callback
    def _start_pulse(self, sensor_id: str) -> None:
        """Show the zone open briefly; the caller notifies listeners."""
        if cancel := self._pulses.pop(sensor_id, None):
            # A second quick open while the first still shows: one longer open, and
            # no on-off-on flicker.
            cancel()

        @callback
        def _end(_now: object) -> None:
            self._pulses.pop(sensor_id, None)
            self.async_update_listeners()

        self._pulses[sensor_id] = async_call_later(self.hass, OPENED_CLOSED_PULSE, _end)

    def in_flight_target(self, partition_id: str) -> PartitionState | None:
        """The newest unanswered command's target for the partition, if any."""
        pending = self._in_flight.get(partition_id)
        return pending[-1].target if pending else None

    async def async_command(
        self,
        partition_id: str,
        target: PartitionState,
        command: Callable[[], Awaitable[Partition]],
    ) -> None:
        """Run an arm/disarm call, publish the partition it returns, then poll again.

        Raises unless the reply shows the panel took the command. When the outcome is
        unknown (timeout, unreadable reply, the caller cancelled) the follow-up polls
        still run, so HA shows what the panel actually did as soon as it can be read.
        """
        entry = _InFlight(target)
        self._in_flight.setdefault(partition_id, []).append(entry)
        self.async_update_listeners()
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
        except BaseException:
            # Cancelled (script restarted, HA stopping) - possibly after ADT took the
            # command. Read the panel back as for any unknown outcome.
            self._schedule_follow_ups()
            raise
        else:
            # Published before the in-flight entry goes, so the entity never shows the
            # pre-command state in between.
            if self.data is not None and self.last_update_success:
                self.async_set_updated_data(
                    replace(
                        self.data,
                        # confirmed_at stays: it dates the last full read, and the
                        # zones were not read here.
                        partitions={**self.data.partitions, partition_id: partition},
                    )
                )
            # After a failed poll the reply is not merged into the stale data (that
            # would mark the zones current again); the follow-up polls read everything
            # afresh.
            self._schedule_follow_ups()
        finally:
            self._finish_in_flight(partition_id, entry)

    @callback
    def _finish_in_flight(self, partition_id: str, entry: _InFlight) -> None:
        pending = self._in_flight.get(partition_id, [])
        # By identity: two presses of the same button are two entries.
        pending[:] = [e for e in pending if e is not entry]
        if not pending:
            self._in_flight.pop(partition_id, None)
        self.async_update_listeners()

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
        """Cancel pending follow-up polls and open pulses."""
        self._cancel_follow_ups()
        for cancel in self._pulses.values():
            cancel()
        self._pulses.clear()
        for hold in self._pushed.values():
            hold.cancel()
        self._pushed.clear()
        self._read_again = False
        if self._read_task is not None:
            self._read_task.cancel()
        await super().async_shutdown()
