"""Regression tests for the 2026-12-08 review findings.

Most failed on e7a0218: a disarm during an alarm dropped after a re-login, one
refused endpoint ending a working session, a cancelled command left unpolled, and no
state shown while a command is in flight. The rest pin how the in-flight state and
the re-send rule behave.
"""

from __future__ import annotations

import asyncio
from typing import Any

from aiohttp import web
from homeassistant.components.alarm_control_panel import AlarmControlPanelState
from homeassistant.config_entries import SOURCE_USER
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
import pytest

from custom_components.adt_control.api import (
    AdtCommandError,
    AdtError,
    PartitionState,
    TwoFactorType,
)
from custom_components.adt_control.const import DOMAIN

from .conftest import make_client
from .fake_adt import CODE, PARTITION_ID, PASSWORD, USERNAME, FakeAdt

PANEL = "alarm_control_panel.test_owner_s_system"


class ReviewFake(FakeAdt):
    """The fake, plus: an active alarm, a slow command, a 403 on the push token."""

    def __init__(self) -> None:
        super().__init__()
        self.active_alarm = False
        self.command_delay = 0.0
        self.command_started = asyncio.Event()
        self.token_status: int | None = None
        # Report this desiredState instead of the state (a command under way).
        self.desired: int | None = None
        # Every /web/api call answers 403, logins included (a dead account).
        self.api_forbidden = False
        # An expired session's request on this path waits this long for its 403.
        self.slow_403_tail: str | None = None
        self.slow_403 = 0.0
        self.slow_seen = asyncio.Event()
        # An expired session's identities call answers 200 with another identity.
        self.dead_identities_200 = False
        # Paths a live session is refused with 403.
        self.refuse_tails: set[str] = set()
        # A live session's identities call answers with this status.
        self.identities_status: int | None = None

    def _partition(self) -> dict[str, Any]:
        data = super()._partition()
        data["attributes"]["hasActiveAlarm"] = self.active_alarm
        if self.desired is not None:
            data["attributes"]["desiredState"] = self.desired
        return data

    async def api(self, request: web.Request) -> web.Response:
        tail = request.match_info["tail"]
        if (reply := await self._special_reply(request, tail)) is not None:
            return reply
        if (
            self.command_delay
            and request.method == "POST"
            and tail.startswith(f"devices/partitions/{PARTITION_ID}/")
        ):
            resp = await super().api(request)  # applied by the cloud first
            self.command_started.set()
            await asyncio.sleep(self.command_delay)
            return resp
        return await super().api(request)

    async def _special_reply(
        self, request: web.Request, tail: str
    ) -> web.Response | None:
        """A 403 or odd reply a test asked for; None to answer normally."""
        sess = self._session(request)
        forbidden = {"errors": [{"detail": "NotAllowed"}]}
        refused = (
            self.api_forbidden
            or (sess is not None and tail in self.refuse_tails)
            or (self.token_status and tail == "websockets/token" and sess is not None)
        )
        if refused:
            status = (
                self.token_status
                if tail == "websockets/token" and self.token_status
                else 403
            )
            return self._json(forbidden, status=status)
        if sess is None and self.slow_403_tail and tail.startswith(self.slow_403_tail):
            self.slow_403_tail = None
            self.slow_seen.set()
            await asyncio.sleep(self.slow_403)
            return self._json(forbidden, status=403)
        if sess is None and self.dead_identities_200 and tail == "identities":
            # Someone, but not this login: a dead session must not pass.
            return self._json({"data": [{"id": "anonymous"}]})
        if sess is not None and self.identities_status and tail == "identities":
            return self._json({"errors": []}, status=self.identities_status)
        return None


@pytest.fixture
def fake() -> ReviewFake:
    """Override conftest's fake."""
    return ReviewFake()


async def _trusted_client(fake: FakeAdt, base_url: str):
    first = make_client(base_url, USERNAME, PASSWORD)
    await first.login()
    await first.send_two_factor_code(TwoFactorType.SMS)
    await first.verify_two_factor_code(CODE, TwoFactorType.SMS)
    trust = await first.trust_device("Home Assistant")
    await first.session.close()
    client = make_client(base_url, USERNAME, PASSWORD, trust)
    await client.login()
    return client


async def _setup(hass: HomeAssistant):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: USERNAME, CONF_PASSWORD: PASSWORD}
    )
    await hass.config_entries.flow.async_configure(result["flow_id"], {"code": CODE})
    await hass.async_block_till_done()
    return hass.config_entries.async_entries(DOMAIN)[0]


# ---- F1: a disarm that would cancel an alarm is silently dropped after a re-login


@pytest.mark.usefixtures("patch_create_client")
async def test_f1_disarm_during_alarm_is_sent_even_after_relogin(
    hass: HomeAssistant, fake: ReviewFake
) -> None:
    """Alarm sounding on a disarmed panel (fire/panic/CO), session expired, disarm pressed."""
    entry = await _setup(hass)
    fake.partition_state = 1
    fake.active_alarm = True
    await entry.runtime_data.coordinator.async_refresh()
    assert hass.states.get(PANEL).state == AlarmControlPanelState.TRIGGERED

    fake.expire_all = True  # the session ends before the press
    await hass.services.async_call(
        "alarm_control_panel", "alarm_disarm", {"entity_id": PANEL}, blocking=True
    )
    # The service call reported success, so the disarm must have reached ADT.
    assert [c[0] for c in fake.commands] == ["disarm"]


# ---- F2: one 403 to one endpoint throws away a working session


async def test_f2_refused_command_keeps_the_session(
    fake: ReviewFake, base_url: str
) -> None:
    """A command answered 403 on a fresh session is a refusal; reads must go on working."""
    client = await _trusted_client(fake, base_url)
    fake.command_status = 403
    try:
        with pytest.raises(AdtCommandError):
            await client.disarm(PARTITION_ID)
        fake.command_status = 200
        # The re-login inside the command succeeded and its read-back worked: the
        # session is fine.
        partition = await client.get_partition(PARTITION_ID)
        assert partition.id == PARTITION_ID
    finally:
        await client.session.close()


@pytest.mark.usefixtures("patch_create_client")
async def test_f2_refused_arm_does_not_block_the_next_disarm(
    hass: HomeAssistant, fake: ReviewFake
) -> None:
    """Arm refused with 403, then disarm: the disarm must reach ADT and the panel stay known."""
    entry = await _setup(hass)
    fake.command_status = 403
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "alarm_control_panel", "alarm_arm_home", {"entity_id": PANEL}, blocking=True
        )
    fake.command_status = 200
    await entry.runtime_data.coordinator.async_refresh()
    assert hass.states.get(PANEL).state == AlarmControlPanelState.ARMED_AWAY
    await hass.services.async_call(
        "alarm_control_panel", "alarm_disarm", {"entity_id": PANEL}, blocking=True
    )
    assert fake.commands[-1][0] == "disarm"
    assert hass.states.get(PANEL).state == AlarmControlPanelState.DISARMED


async def test_f2_push_token_403_does_not_break_polling(
    fake: ReviewFake, base_url: str
) -> None:
    """The push task's token call answering 403 must not log the poll out or re-post the password each time."""
    client = await _trusted_client(fake, base_url)
    fake.token_status = 403
    posts = fake.login_posts
    try:
        with pytest.raises(AdtError):
            await client.get_websocket_endpoint()
        # What the coordinator's poll does next:
        partition = await client.get_partition(PARTITION_ID)
        assert partition.id == PARTITION_ID
        with pytest.raises(AdtError):
            await client.get_websocket_endpoint()
        # The session still answers, so no password is posted at all.
        assert fake.login_posts == posts
    finally:
        await client.session.close()


# ---- F3: a cancelled service call leaves a sent command unshown and unpolled


@pytest.mark.usefixtures("patch_create_client")
async def test_f3_cancelled_command_still_gets_follow_up_polls(
    hass: HomeAssistant, fake: ReviewFake
) -> None:
    """Disarm reaches ADT, the caller is cancelled before the reply (script restart, timeout)."""
    entry = await _setup(hass)
    coordinator = entry.runtime_data.coordinator
    fake.command_delay = 5
    task = hass.async_create_task(
        hass.services.async_call(
            "alarm_control_panel", "alarm_disarm", {"entity_id": PANEL}, blocking=True
        )
    )
    async with asyncio.timeout(5):
        await fake.command_started.wait()
    assert fake.partition_state == 1  # the cloud took it
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    fake.command_delay = 0
    # HA still shows armed_away; the 5/30/90 s follow-ups are what would correct it soon.
    assert coordinator._follow_ups, (
        "no follow-up poll scheduled after a cancelled command"
    )


# ---- F4: nothing is shown while the command is in flight


@pytest.mark.usefixtures("patch_create_client")
async def test_f4_state_while_command_in_flight(
    hass: HomeAssistant, fake: ReviewFake
) -> None:
    """Between the press and ADT's reply the panel should show disarming, not armed_away."""
    await _setup(hass)
    fake.command_delay = 0.3
    task = hass.async_create_task(
        hass.services.async_call(
            "alarm_control_panel", "alarm_disarm", {"entity_id": PANEL}, blocking=True
        )
    )
    async with asyncio.timeout(5):
        await fake.command_started.wait()
    in_flight = hass.states.get(PANEL).state
    await task
    assert hass.states.get(PANEL).state == AlarmControlPanelState.DISARMED
    assert in_flight == AlarmControlPanelState.DISARMING


@pytest.mark.usefixtures("patch_create_client")
async def test_refused_command_does_not_stay_shown_in_flight(
    hass: HomeAssistant, fake: ReviewFake
) -> None:
    """A refused disarm drops its in-flight state: the panel shows armed_away again."""
    await _setup(hass)
    fake.command_status = 403
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "alarm_control_panel", "alarm_disarm", {"entity_id": PANEL}, blocking=True
        )
    assert hass.states.get(PANEL).state == AlarmControlPanelState.ARMED_AWAY


async def test_repeated_refused_commands_post_no_password(
    fake: ReviewFake, base_url: str
) -> None:
    """An automation retrying a refused disarm must not post the password each time."""
    client = await _trusted_client(fake, base_url)
    fake.command_status = 403
    posts = fake.login_posts
    try:
        for _ in range(5):
            with pytest.raises(AdtCommandError):
                await client.disarm(PARTITION_ID)
        assert fake.login_posts == posts
    finally:
        await client.session.close()


async def test_dead_session_backs_off_as_before(
    fake: ReviewFake, base_url: str
) -> None:
    """Every API call answers 403: one password POST, then the login back-off."""
    client = await _trusted_client(fake, base_url)
    posts = fake.login_posts
    fake.api_forbidden = True
    try:
        for _ in range(4):
            with pytest.raises(AdtError):
                await client.get_partition(PARTITION_ID)
            with pytest.raises(AdtError):
                await client.disarm(PARTITION_ID)
        assert fake.login_posts <= posts + 1
    finally:
        await client.session.close()


@pytest.mark.parametrize(
    ("state", "desired", "alarm", "resent"),
    [
        (1, 1, False, False),  # settled: nothing to do
        (1, 1, True, True),  # alarm sounding: the disarm cancels it
        (3, 1, False, True),  # disarm asked for, not done yet
        (1, 3, False, True),  # an arm under way: disarm must go out
    ],
)
async def test_resend_after_relogin(
    fake: ReviewFake, base_url: str, *, state, desired, alarm, resent
) -> None:
    """After a re-login, a disarm is re-sent unless the panel is settled disarmed."""
    client = await _trusted_client(fake, base_url)
    fake.partition_state = state
    fake.desired = desired
    fake.active_alarm = alarm
    fake.expire_all = True
    try:
        await client.disarm(PARTITION_ID)
        assert bool(fake.commands) is resent
    except AdtError:
        assert resent  # sent, then the fake's reply did not satisfy the check
    finally:
        await client.session.close()


def _record_panel_states(hass: HomeAssistant) -> list[str]:
    seen: list[str] = []

    @callback
    def _listener(event: Event) -> None:
        if event.data["entity_id"] == PANEL:
            seen.append(event.data["new_state"].state)

    hass.bus.async_listen("state_changed", _listener)
    return seen


@pytest.mark.usefixtures("patch_create_client")
async def test_reply_is_published_before_the_press_is_forgotten(
    hass: HomeAssistant, fake: ReviewFake
) -> None:
    """Arm from disarmed: arming, then armed_away - never disarmed in between."""
    entry = await _setup(hass)
    fake.partition_state = 1
    await entry.runtime_data.coordinator.async_refresh()
    seen = _record_panel_states(hass)
    await hass.services.async_call(
        "alarm_control_panel", "alarm_arm_away", {"entity_id": PANEL}, blocking=True
    )
    assert seen == [AlarmControlPanelState.ARMING, AlarmControlPanelState.ARMED_AWAY]


@pytest.mark.usefixtures("patch_create_client")
async def test_newest_command_shows(hass: HomeAssistant, fake: ReviewFake) -> None:
    """Arm in flight, then a disarm queued behind it: the newer one shows.

    The entity's PARALLEL_UPDATES = 1 holds a second service call until the first
    ends, so this drives the coordinator directly, as any other caller would.
    """
    entry = await _setup(hass)
    coordinator = entry.runtime_data.coordinator
    client = coordinator.client
    fake.partition_state = 1
    await coordinator.async_refresh()
    seen = _record_panel_states(hass)
    disarmed_again = asyncio.Event()

    @callback
    def _on_disarmed(event: Event) -> None:
        if (
            event.data["entity_id"] == PANEL
            and event.data["new_state"].state == AlarmControlPanelState.DISARMED
        ):
            disarmed_again.set()

    hass.bus.async_listen("state_changed", _on_disarmed)
    fake.command_delay = 0.2
    away = hass.async_create_task(
        coordinator.async_command(
            PARTITION_ID,
            PartitionState.ARMED_AWAY,
            lambda: client.arm_away(PARTITION_ID),
        )
    )
    async with asyncio.timeout(5):
        await fake.command_started.wait()
    disarm = hass.async_create_task(
        coordinator.async_command(
            PARTITION_ID, PartitionState.DISARMED, lambda: client.disarm(PARTITION_ID)
        )
    )
    async with asyncio.timeout(5):
        await disarmed_again.wait()
    assert not away.done()  # shown while the arm is still in flight
    async with asyncio.timeout(5):
        await asyncio.gather(away, disarm)
    assert seen == [
        AlarmControlPanelState.ARMING,
        AlarmControlPanelState.DISARMED,  # the disarm: newest wins
        AlarmControlPanelState.DISARMING,  # the arm's reply: armed, disarm pending
        AlarmControlPanelState.DISARMED,
    ]


@pytest.mark.usefixtures("patch_create_client")
async def test_unknown_partition_state_shows_unknown(
    hass: HomeAssistant, fake: ReviewFake
) -> None:
    entry = await _setup(hass)
    fake.partition_state = 0
    fake.desired = 1
    await entry.runtime_data.coordinator.async_refresh()
    assert hass.states.get(PANEL).state == "unknown"


@pytest.mark.usefixtures("patch_create_client")
async def test_cloud_reported_arming_shows_arming(
    hass: HomeAssistant, fake: ReviewFake
) -> None:
    entry = await _setup(hass)
    fake.partition_state = 1
    fake.desired = 3
    await entry.runtime_data.coordinator.async_refresh()
    assert hass.states.get(PANEL).state == AlarmControlPanelState.ARMING


async def test_path_that_works_again_logs_in_again_at_once(
    fake: ReviewFake, base_url: str
) -> None:
    """Once a refused path answers again, a later session expiry on it logs in at once."""
    client = await _trusted_client(fake, base_url)
    fake.token_status = 403
    try:
        with pytest.raises(AdtError):
            await client.get_websocket_endpoint()
        fake.token_status = None
        assert await client.get_websocket_endpoint()
        fake.expire_all = True  # the session ends; the path is not refused any more
        assert await client.get_websocket_endpoint()
    finally:
        await client.session.close()


async def test_path_refused_on_a_fresh_session_keeps_it(
    fake: ReviewFake, base_url: str
) -> None:
    """Expired session, re-login, and the path still refuses: the new session stays."""
    client = await _trusted_client(fake, base_url)
    fake.expire_all = True
    fake.token_status = 403
    try:
        with pytest.raises(AdtError):
            await client.get_websocket_endpoint()
        posts = fake.login_posts
        assert await client.get_partition(PARTITION_ID)
        assert fake.login_posts == posts
    finally:
        await client.session.close()


@pytest.mark.usefixtures("patch_create_client")
async def test_same_command_twice_each_stays_until_answered(
    hass: HomeAssistant, fake: ReviewFake
) -> None:
    """Two arm_away calls: the first one ending must not forget the second."""
    entry = await _setup(hass)
    coordinator = entry.runtime_data.coordinator
    client = coordinator.client
    fake.partition_state = 1
    await coordinator.async_refresh()
    fake.command_ignored_desired = 1  # ADT answers without taking the arm
    fake.command_delay = 0.2

    def arm() -> asyncio.Task:
        return hass.async_create_task(
            coordinator.async_command(
                PARTITION_ID,
                PartitionState.ARMED_AWAY,
                lambda: client.arm_away(PARTITION_ID),
            )
        )

    first = arm()
    async with asyncio.timeout(5):
        await fake.command_started.wait()
    second = arm()
    async with asyncio.timeout(5):
        with pytest.raises(HomeAssistantError):
            await first
    assert not second.done()
    assert hass.states.get(PANEL).state == AlarmControlPanelState.ARMING
    async with asyncio.timeout(5):
        with pytest.raises(HomeAssistantError):
            await second
    assert hass.states.get(PANEL).state == AlarmControlPanelState.DISARMED


# ---- second review (2026-12-08)


async def test_command_in_flight_across_another_callers_relogin(
    fake: ReviewFake, base_url: str
) -> None:
    """A disarm's 403 arrives after the push task logged in again: re-send, not refuse."""
    client = await _trusted_client(fake, base_url)
    fake.expire_all = True
    fake.slow_403_tail = f"devices/partitions/{PARTITION_ID}/"
    fake.slow_403 = 0.5
    try:
        cmd = asyncio.ensure_future(client.disarm(PARTITION_ID))
        async with asyncio.timeout(5):
            await fake.slow_seen.wait()
        assert await client.get_websocket_endpoint()  # logs in again meanwhile
        async with asyncio.timeout(5):
            await cmd
        assert [c[0] for c in fake.commands] == ["disarm"]
    finally:
        await client.session.close()


async def test_read_in_flight_across_another_callers_relogin(
    fake: ReviewFake, base_url: str
) -> None:
    client = await _trusted_client(fake, base_url)
    fake.expire_all = True
    fake.slow_403_tail = f"devices/partitions/{PARTITION_ID}"
    fake.slow_403 = 0.5
    try:
        read = asyncio.ensure_future(client.get_partition(PARTITION_ID))
        async with asyncio.timeout(5):
            await fake.slow_seen.wait()
        assert await client.get_websocket_endpoint()
        async with asyncio.timeout(5):
            assert (await read).id == PARTITION_ID
    finally:
        await client.session.close()


async def test_dead_session_with_empty_identities_still_logs_in(
    fake: ReviewFake, base_url: str
) -> None:
    """An expired session whose identities call answers 200 with no identity."""
    client = await _trusted_client(fake, base_url)
    fake.expire_all = True
    fake.dead_identities_200 = True
    try:
        assert (await client.get_partition(PARTITION_ID)).id == PARTITION_ID
    finally:
        await client.session.close()


async def test_probe_error_counts_as_dead(fake: ReviewFake, base_url: str) -> None:
    """A 5xx from the identities probe is not proof the session works: log in."""
    client = await _trusted_client(fake, base_url)
    fake.refuse_tails = {"websockets/token"}
    fake.identities_status = 500
    posts = fake.login_posts
    try:
        with pytest.raises(AdtError):
            await client.get_websocket_endpoint()
        assert fake.login_posts == posts + 1
    finally:
        await client.session.close()


async def test_flaky_probe_posts_the_password_once_per_back_off(
    fake: ReviewFake, base_url: str
) -> None:
    """A refused path, and a probe that fails before each login: one post, then wait."""
    client = await _trusted_client(fake, base_url)
    fake.refuse_tails = {"websockets/token"}
    posts = fake.login_posts
    real_alive = client._session_alive
    calls = 0

    async def flaky_alive() -> bool:
        nonlocal calls
        calls += 1
        return False if calls % 2 else await real_alive()

    client._session_alive = flaky_alive  # type: ignore[method-assign]
    try:
        for _ in range(5):
            with pytest.raises(AdtError):
                await client.get_websocket_endpoint()
        assert fake.login_posts == posts + 1
    finally:
        await client.session.close()


@pytest.mark.parametrize("command", [False, True])
async def test_login_that_does_not_help_drops_the_session(
    fake: ReviewFake, base_url: str, command: bool
) -> None:
    """403 before and after a login, and the probe fails both times: the session is
    dropped and the back-off stops the next login."""
    client = await _trusted_client(fake, base_url)
    path = f"devices/partitions/{PARTITION_ID}"
    fake.refuse_tails = {f"{path}/disarm"} if command else {path}

    async def dead() -> bool:
        return False

    client._session_alive = dead  # type: ignore[method-assign]
    posts = fake.login_posts
    try:
        for _ in range(3):
            with pytest.raises(AdtError):
                if command:
                    await client.disarm(PARTITION_ID)
                else:
                    await client.get_partition(PARTITION_ID)
        assert fake.login_posts == posts + 1
        assert not client._logged_in
    finally:
        await client.session.close()


@pytest.mark.usefixtures("patch_create_client")
async def test_refused_command_still_polls_again(
    hass: HomeAssistant, fake: ReviewFake
) -> None:
    entry = await _setup(hass)
    fake.command_status = 403
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "alarm_control_panel", "alarm_disarm", {"entity_id": PANEL}, blocking=True
        )
    assert entry.runtime_data.coordinator._follow_ups


async def _hold_command(hass, fake, coordinator, target, send):
    fake.command_delay = 5
    task = hass.async_create_task(coordinator.async_command(PARTITION_ID, target, send))
    async with asyncio.timeout(5):
        await fake.command_started.wait()
    return task


@pytest.mark.usefixtures("patch_create_client")
async def test_alarm_shows_over_a_command_in_flight(
    hass: HomeAssistant, fake: ReviewFake
) -> None:
    entry = await _setup(hass)
    coordinator = entry.runtime_data.coordinator
    fake.partition_state = 1
    fake.active_alarm = True
    await coordinator.async_refresh()
    task = await _hold_command(
        hass,
        fake,
        coordinator,
        PartitionState.ARMED_AWAY,
        lambda: coordinator.client.arm_away(PARTITION_ID),
    )
    try:
        assert hass.states.get(PANEL).state == AlarmControlPanelState.TRIGGERED
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.usefixtures("patch_create_client")
async def test_command_in_flight_beats_the_clouds_desired_state(
    hass: HomeAssistant, fake: ReviewFake
) -> None:
    """The cloud is arming; a disarm sent from HA shows until ADT answers."""
    entry = await _setup(hass)
    coordinator = entry.runtime_data.coordinator
    fake.partition_state = 3
    fake.desired = 1
    await coordinator.async_refresh()
    assert hass.states.get(PANEL).state == AlarmControlPanelState.DISARMING
    task = await _hold_command(
        hass,
        fake,
        coordinator,
        PartitionState.ARMED_AWAY,
        lambda: coordinator.client.arm_away(PARTITION_ID),
    )
    try:
        assert hass.states.get(PANEL).state == AlarmControlPanelState.ARMED_AWAY
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
