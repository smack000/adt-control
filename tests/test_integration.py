"""Config flow and setup against the fake control.adt.com."""

from __future__ import annotations

from homeassistant.components.alarm_control_panel import AlarmControlPanelState
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
import pytest

from custom_components.adt_control.const import (
    CONF_SYSTEM_ID,
    CONF_TRUST_COOKIE,
    DOMAIN,
)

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
