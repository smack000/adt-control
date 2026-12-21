"""Config flow and setup against the fake control.adt.com."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import json

from homeassistant.components.alarm_control_panel import AlarmControlPanelState
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.adt_control.const import (
    CONF_SYSTEM_ID,
    CONF_TRUST_COOKIE,
    DOMAIN,
)
from custom_components.adt_control.websocket import PushMessage

from .fake_adt import CODE, PASSWORD, SYSTEM_ID, UNIT, USERNAME, FakeAdt

pytestmark = pytest.mark.usefixtures("patch_create_client")

PANEL = "alarm_control_panel.test_owner_s_system"


async def _run_flow(hass: HomeAssistant, fake: FakeAdt) -> dict:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: f" {USERNAME} ", CONF_PASSWORD: PASSWORD}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "two_factor"
    assert fake.codes_sent == 1
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"code": "000000"}
    )
    assert result["errors"] == {"base": "invalid_code"}
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"code": CODE}
    )


async def test_flow_with_2fa(hass: HomeAssistant, fake: FakeAdt) -> None:
    """Login, SMS code, trust, entry."""
    result = await _run_flow(hass, fake)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "TEST OWNER's System"
    data = result["data"]
    assert data[CONF_USERNAME] == USERNAME
    assert data[CONF_SYSTEM_ID] == SYSTEM_ID
    assert data[CONF_TRUST_COOKIE] in fake.trusted_ids
    await hass.async_block_till_done()


async def test_bad_password(hass: HomeAssistant, fake: FakeAdt) -> None:
    """A refused login shows invalid_auth and sends no code."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: USERNAME, CONF_PASSWORD: "wrong"}
    )
    assert result["errors"] == {"base": "invalid_auth"}
    assert fake.codes_sent == 0


async def test_setup_entities_and_commands(hass: HomeAssistant, fake: FakeAdt) -> None:
    """After the flow the panel and zones load; disarm and arm reach the fake."""
    await _run_flow(hass, fake)
    await hass.async_block_till_done()
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert entry.state is ConfigEntryState.LOADED

    assert hass.states.get(PANEL).state == AlarmControlPanelState.ARMED_AWAY
    assert (
        hass.states.get("binary_sensor.test_owner_s_system_front_door").state == "off"
    )
    assert (
        hass.states.get("binary_sensor.test_owner_s_system_front_door").attributes[
            "device_class"
        ]
        == "door"
    )
    assert (
        hass.states.get("binary_sensor.test_owner_s_system_1st_floor_heat").attributes[
            "device_class"
        ]
        == "heat"
    )
    assert hass.states.get("binary_sensor.test_owner_s_system_key_fob_1") is None  # fob
    assert hass.states.get("sensor.test_owner_s_system_back_door_battery").state == "40"

    await hass.services.async_call(
        "alarm_control_panel", "alarm_disarm", {"entity_id": PANEL}, blocking=True
    )
    assert hass.states.get(PANEL).state == AlarmControlPanelState.DISARMED
    await hass.services.async_call(
        "alarm_control_panel", "alarm_arm_away", {"entity_id": PANEL}, blocking=True
    )
    assert hass.states.get(PANEL).state == AlarmControlPanelState.ARMED_AWAY
    assert [c[0] for c in fake.commands] == ["disarm", "armAway"]

    fake.sensor_overrides[f"{UNIT}-1"] = 2
    await entry.runtime_data.coordinator.async_refresh()
    assert hass.states.get("binary_sensor.test_owner_s_system_front_door").state == "on"

    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_lost_trust_starts_reauth(hass: HomeAssistant, fake: FakeAdt) -> None:
    """If ADT forgets the trusted device, setup asks for reauth instead of looping."""
    await _run_flow(hass, fake)
    await hass.async_block_till_done()
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    fake.trusted_ids.clear()
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress()
    assert any(f["context"]["source"] == "reauth" for f in flows)


# ---- regressions for the 2026-12-07 review (Fable + Copilot)


async def _setup(hass: HomeAssistant, fake: FakeAdt):
    await _run_flow(hass, fake)
    await hass.async_block_till_done()
    return hass.config_entries.async_entries(DOMAIN)[0]


async def test_unknown_sensor_state_is_unknown(
    hass: HomeAssistant, fake: FakeAdt
) -> None:
    """A state number the integration does not know shows unknown, never 'off'."""
    entry = await _setup(hass, fake)
    fake.sensor_overrides[f"{UNIT}-3"] = 7  # smoke detector, unmapped value
    await entry.runtime_data.coordinator.async_refresh()
    assert (
        hass.states.get("binary_sensor.test_owner_s_system_1st_floor_smk").state
        == "unknown"
    )


async def test_command_not_taken_raises(hass: HomeAssistant, fake: FakeAdt) -> None:
    """A disarm the panel does not take fails the service call; the panel stays armed."""
    await _setup(hass, fake)
    fake.command_ignored_desired = 3
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "alarm_control_panel", "alarm_disarm", {"entity_id": PANEL}, blocking=True
        )
    assert hass.states.get(PANEL).state == AlarmControlPanelState.ARMED_AWAY


async def test_failed_poll_makes_entities_unavailable(
    hass: HomeAssistant, fake: FakeAdt
) -> None:
    """The last good state is not shown as current once a read fails.

    Zones go unavailable; the panel shows unknown but stays usable (see the next test).
    """
    entry = await _setup(hass, fake)
    fake.api_html_status = 502
    await entry.runtime_data.coordinator.async_refresh()
    assert hass.states.get(PANEL).state == "unknown"
    assert (
        hass.states.get("binary_sensor.test_owner_s_system_front_door").state
        == "unavailable"
    )


async def test_reauth_after_lost_trust_completes(
    hass: HomeAssistant, fake: FakeAdt
) -> None:
    """Lost trust -> reauth -> new code -> entry loads again with the new cookie."""
    entry = await _setup(hass, fake)
    fake.trusted_ids.clear()
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    flow = next(
        f
        for f in hass.config_entries.flow.async_progress()
        if f["context"]["source"] == "reauth"
    )
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {CONF_PASSWORD: PASSWORD}
    )
    assert result["step_id"] == "two_factor"
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"code": CODE}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data[CONF_TRUST_COOKIE] in fake.trusted_ids


async def test_push_sensor_present(hass: HomeAssistant, fake: FakeAdt) -> None:
    """The push connection is visible (off here: push is patched out in tests)."""
    await _setup(hass, fake)
    assert (
        hass.states.get("binary_sensor.test_owner_s_system_push_connection").state
        == "off"
    )


def door_event(device: int, event: int | None) -> PushMessage:
    """A push frame shaped like the live ones (2026-12-21), through the real parser."""
    frame = {
        "EventDateUtc": "2026-12-21T17:47:24.117Z",
        "UnitId": int(UNIT),
        "DeviceId": device,
        "EventValue": 0.0,
        "CorrelatedId": None,
        "QstringForExtraData": None,
        "DeviceType": 1,
    }
    if event is not None:
        frame["EventType"] = event
    msg = PushMessage.parse(json.dumps(frame))
    assert msg is not None
    return msg


def watch(hass: HomeAssistant, entity_id: str) -> list[str]:
    """Every state the entity is written with, in order."""
    seen: list[str] = []
    hass.bus.async_listen(
        "state_changed",
        lambda e: (
            seen.append(e.data["new_state"].state)
            if e.data["entity_id"] == entity_id
            else None
        ),
    )
    return seen


def later(hass: HomeAssistant, seconds: float) -> None:
    """Fire the timers due within ``seconds``."""
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))


def settle(coordinator, sensor_id: str) -> None:
    """Age a hold past PUSHED_STATE_SETTLE, as if the push came 30 s ago."""
    coordinator._pushed[sensor_id].set_at -= 30


DOOR = "binary_sensor.test_owner_s_system_front_door"


async def test_opened_closed_push_shows_a_brief_open(
    hass: HomeAssistant, fake: FakeAdt
) -> None:
    """A quick open is one OpenedClosed push; REST never shows it open, so HA must.

    Seen live 2026-12-21: the panel reports a door opened and shut within 30 s as a
    single EventType 100, after the close, and devices/sensors reads "closed" throughout.
    """
    entry = await _setup(hass, fake)
    coordinator = entry.runtime_data.coordinator
    seen = watch(hass, DOOR)

    await coordinator.async_handle_push(door_event(1, 100))
    await hass.async_block_till_done()
    assert hass.states.get(DOOR).state == "on"

    # Still open after the read the push started; closed soon after the 1 s pulse.
    later(hass, 1.5)
    await hass.async_block_till_done()
    assert hass.states.get(DOOR).state == "off"
    assert seen == ["on", "off"]

    # A second quick open during the pulse extends it: one on/off pair, no flicker.
    seen.clear()
    await coordinator.async_handle_push(door_event(1, 100))
    await hass.async_block_till_done()
    await coordinator.async_handle_push(door_event(1, 100))
    await hass.async_block_till_done()
    later(hass, 5)
    await hass.async_block_till_done()
    assert seen == ["on", "off"]

    # A Closed push during the pulse ends it at once; an Opened push ends the pulse
    # and keeps the zone open.
    seen.clear()
    await coordinator.async_handle_push(door_event(1, 100))
    await hass.async_block_till_done()
    await coordinator.async_handle_push(door_event(1, 0))
    await hass.async_block_till_done()
    assert seen == ["on", "off"]
    await coordinator.async_handle_push(door_event(1, 100))
    await coordinator.async_handle_push(door_event(1, 15))
    await hass.async_block_till_done()
    assert not coordinator.is_pulsing(f"{UNIT}-1")
    assert coordinator.pushed_state(f"{UNIT}-1") == 2  # OPEN
    assert hass.states.get(DOOR).state == "on"

    # Unknown device, no event type, a motion zone, or a monitoring event: nothing set.
    monitoring = PushMessage.parse(
        json.dumps(
            {
                "EventDateUtc": "2026-12-21T17:47:24.117Z",
                "UnitId": int(UNIT),
                "DeviceId": 2,
                "EventType": 0,
                "CorrelatedEventId": 5,
            }
        )
    )
    for stray, sid in (
        (door_event(9999, 100), f"{UNIT}-9999"),
        (door_event(1, None), f"{UNIT}-1"),
        (door_event(7, 15), f"{UNIT}-7"),
        (door_event(7, 100), f"{UNIT}-7"),
        (monitoring, f"{UNIT}-2"),
    ):
        if hold := coordinator._pushed.pop(sid, None):
            hold.cancel()
        await coordinator.async_handle_push(stray)
        await hass.async_block_till_done()
        assert not coordinator.is_pulsing(sid), stray
        assert coordinator.pushed_state(sid) is None, stray
    assert (
        hass.states.get("binary_sensor.test_owner_s_system_back_motion").state == "off"
    )
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_opened_closed_while_shown_open_has_no_off_edge(
    hass: HomeAssistant, fake: FakeAdt
) -> None:
    """OpenedClosed on a zone shown open: it stays on through the pulse, then goes off."""
    entry = await _setup(hass, fake)
    coordinator = entry.runtime_data.coordinator
    fake.sensor_overrides[f"{UNIT}-1"] = 2
    await coordinator.async_refresh()
    assert hass.states.get(DOOR).state == "on"
    seen = watch(hass, DOOR)
    await coordinator.async_handle_push(door_event(1, 100))
    await hass.async_block_till_done()
    later(hass, 5)
    await hass.async_block_till_done()
    assert seen == ["off"]
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_read_started_before_a_push_does_not_end_its_hold(
    hass: HomeAssistant, fake: FakeAdt
) -> None:
    """A read that got "closed" before the Closed push arrived proves nothing about it."""
    entry = await _setup(hass, fake)
    coordinator = entry.runtime_data.coordinator
    real_get_sensors = coordinator.client.get_sensors

    async def push_during_read(ids):
        result = await real_get_sensors(ids)  # reads "closed"
        await coordinator.async_handle_push(door_event(1, 0))
        settle(coordinator, f"{UNIT}-1")  # even an old enough hold
        return result

    coordinator.client.get_sensors = push_during_read
    await coordinator.async_refresh()
    coordinator.client.get_sensors = real_get_sensors
    assert coordinator.pushed_state(f"{UNIT}-1") is not None

    # A later read still lagging at "open" does not override the Closed push.
    fake.sensor_overrides[f"{UNIT}-1"] = 2
    await coordinator.async_refresh()
    assert hass.states.get(DOOR).state == "off"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_opened_and_closed_push_win_over_a_lagging_read(
    hass: HomeAssistant, fake: FakeAdt
) -> None:
    """The read right after a push can still return the old state; the push wins.

    Seen live 2026-12-21: the Garage Door's Closed push at 12:11:46.985, a read 0.1 s
    later still said open, and HA showed it closed only 18 s later on another read.
    """
    entry = await _setup(hass, fake)
    coordinator = entry.runtime_data.coordinator
    sid = f"{UNIT}-1"

    # Opened, but ADT's REST state still says closed.
    await coordinator.async_handle_push(door_event(1, 15))
    await hass.async_block_till_done()
    assert hass.states.get(DOOR).state == "on"

    # Closed arrives while REST still says open: the push wins, poll after poll.
    fake.sensor_overrides[sid] = 2
    await coordinator.async_handle_push(door_event(1, 0))
    await hass.async_block_till_done()
    assert hass.states.get(DOOR).state == "off"
    await coordinator.async_refresh()
    assert hass.states.get(DOOR).state == "off"

    # A read that agrees within the settle time does not end the hold yet: one that
    # agrees after it does, and from then on REST is believed.
    fake.sensor_overrides[sid] = 1
    await coordinator.async_refresh()
    assert coordinator.pushed_state(sid) is not None
    settle(coordinator, sid)
    await coordinator.async_refresh()
    assert coordinator.pushed_state(sid) is None
    fake.sensor_overrides[sid] = 2
    await coordinator.async_refresh()
    assert hass.states.get(DOOR).state == "on"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_hold_expiry_waits_for_a_fresh_read(
    hass: HomeAssistant, fake: FakeAdt
) -> None:
    """At expiry the hold stays until a new read: never a flip to the stale read."""
    entry = await _setup(hass, fake)
    coordinator = entry.runtime_data.coordinator
    sid = f"{UNIT}-1"
    fake.sensor_overrides[sid] = 2  # REST lagging at open
    await coordinator.async_refresh()
    seen = watch(hass, DOOR)
    await coordinator.async_handle_push(door_event(1, 0))
    await hass.async_block_till_done()
    assert hass.states.get(DOOR).state == "off"

    # REST catches up with no read in between. The hold's reads at 21 and 40 s and
    # its expiry at 60 s each ask for a read (recorded here, not run: moving the clock
    # this far would also time out the fake's HTTP); until one runs, nothing flips.
    fake.sensor_overrides[sid] = 1
    asked: list[float] = []
    real_request = coordinator._request_read
    coordinator._request_read = lambda: asked.append(1)
    for seconds in (21, 40, 61):
        later(hass, seconds)
        await hass.async_block_till_done()
    coordinator._request_read = real_request
    assert len(asked) == 3
    assert coordinator.pushed_state(sid) is not None
    assert "on" not in seen

    # REST never caught up: the first read completing after the hold's 60 s ends it,
    # whatever it says.
    fake.sensor_overrides[sid] = 2
    coordinator._pushed[sid].set_at -= 61
    await coordinator.async_refresh()
    assert coordinator.pushed_state(sid) is None
    assert hass.states.get(DOOR).state == "on"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_read_does_not_end_a_hold_replaced_while_it_ran(
    hass: HomeAssistant, fake: FakeAdt
) -> None:
    """Only the hold the read started with can be ended by it."""
    entry = await _setup(hass, fake)
    coordinator = entry.runtime_data.coordinator
    sid = f"{UNIT}-1"
    await coordinator.async_handle_push(door_event(1, 0))
    settle(coordinator, sid)
    first = coordinator._pushed[sid]
    real_get_sensors = coordinator.client.get_sensors

    async def push_again_during_read(ids):
        result = await real_get_sensors(ids)  # reads "closed": agrees with both
        await coordinator.async_handle_push(door_event(1, 0))
        return result

    coordinator.client.get_sensors = push_again_during_read
    await coordinator.async_refresh()
    coordinator.client.get_sensors = real_get_sensors
    assert coordinator._pushed[sid] is not first
    assert coordinator.pushed_state(sid) is not None
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_reads_asked_for_during_a_read_are_not_dropped(
    hass: HomeAssistant, fake: FakeAdt
) -> None:
    """A push during a running read gets a read of its own; a burst shares one."""
    entry = await _setup(hass, fake)
    coordinator = entry.runtime_data.coordinator
    real_get_sensors = coordinator.client.get_sensors
    gate = asyncio.Event()
    started = asyncio.Event()
    reads = 0

    async def gated(ids):
        nonlocal reads
        reads += 1
        started.set()
        await gate.wait()
        return await real_get_sensors(ids)

    coordinator.client.get_sensors = gated
    await coordinator.async_handle_push(door_event(1, 0))
    async with asyncio.timeout(5):
        await started.wait()
    assert reads == 1  # running, blocked
    for _ in range(3):
        await coordinator.async_handle_push(door_event(1, 15))
    gate.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert reads == 2
    coordinator.client.get_sensors = real_get_sensors
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_unload_with_pulse_and_hold_pending(
    hass: HomeAssistant, fake: FakeAdt
) -> None:
    """Unloading cancels the pulse, the hold's reads and its expiry."""
    entry = await _setup(hass, fake)
    coordinator = entry.runtime_data.coordinator
    await coordinator.async_handle_push(door_event(1, 100))
    await hass.async_block_till_done()
    assert coordinator.is_pulsing(f"{UNIT}-1")
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert not coordinator._pulses
    assert not coordinator._pushed
    reads = 0

    async def counting(ids):
        nonlocal reads
        reads += 1
        return {}

    coordinator.client.get_sensors = counting
    later(hass, 120)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert reads == 0


# ---- round two


async def test_panel_stays_usable_after_failed_poll(
    hass: HomeAssistant, fake: FakeAdt
) -> None:
    """The panel shows unknown, not unavailable, so an arm still runs and reports."""
    entry = await _setup(hass, fake)
    fake.api_html_status = 502
    await entry.runtime_data.coordinator.async_refresh()
    assert hass.states.get(PANEL).state == "unknown"
    fake.api_html_status = None
    await hass.services.async_call(
        "alarm_control_panel", "alarm_disarm", {"entity_id": PANEL}, blocking=True
    )
    assert fake.commands[-1][0] == "disarm"


async def test_trust_failure_after_code_restarts(
    hass: HomeAssistant, fake: FakeAdt
) -> None:
    """Code accepted but trust fails: the flow ends cleanly asking for a fresh start."""
    fake.trust_status = 503
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: USERNAME, CONF_PASSWORD: PASSWORD}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"code": CODE}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "two_factor_interrupted"


async def test_panel_hides_stale_attributes(hass: HomeAssistant, fake: FakeAdt) -> None:
    """After a failed poll the panel shows only when it was last read."""
    entry = await _setup(hass, fake)
    fake.api_html_status = 502
    await entry.runtime_data.coordinator.async_refresh()
    attrs = hass.states.get(PANEL).attributes
    assert "adt_desired_state" not in attrs
    assert "confirmed_at" in attrs
