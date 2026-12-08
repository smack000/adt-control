"""Client tests against the fake control.adt.com."""

from __future__ import annotations

import asyncio

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
import pytest

from custom_components.adt_control import websocket as push
from custom_components.adt_control.api import (
    AdtAuthError,
    AdtCommandError,
    AdtCommandUnconfirmedError,
    AdtConnectionError,
    AdtTwoFactorRequiredError,
    PartitionState,
    TwoFactorType,
)
from custom_components.adt_control.websocket import (
    PushListener,
    PushMessage,
    describe,
    reconnect_delay,
)

from .conftest import make_client
from .fake_adt import CODE, PARTITION_ID, PASSWORD, SYSTEM_ID, UNIT, USERNAME, FakeAdt


async def _trusted_client(fake: FakeAdt, base_url: str):
    """Do 2FA once and return a client logged in with the trust cookie."""
    first = make_client(base_url, USERNAME, PASSWORD)
    await first.login()
    await first.send_two_factor_code(TwoFactorType.SMS)
    await first.verify_two_factor_code(CODE, TwoFactorType.SMS)
    trust = await first.trust_device("Home Assistant")
    await first.session.close()
    client = make_client(base_url, USERNAME, PASSWORD, trust)
    info = await client.login()
    assert info.device_trusted
    return client


async def test_untrusted_login_then_2fa(fake: FakeAdt, base_url: str) -> None:
    """An untrusted login gets 409 on data until the code is verified."""
    client = make_client(base_url, USERNAME, PASSWORD)
    info = await client.login()
    assert not info.device_trusted
    assert info.enabled & TwoFactorType.SMS
    assert client.selected_system_id == SYSTEM_ID
    with pytest.raises(AdtTwoFactorRequiredError):
        await client.get_systems()

    await client.send_two_factor_code(TwoFactorType.SMS)
    with pytest.raises(AdtCommandError):
        await client.verify_two_factor_code("000000", TwoFactorType.SMS)
    await client.verify_two_factor_code(CODE, TwoFactorType.SMS)
    trust = await client.trust_device("Home Assistant")
    assert trust.startswith("device-")
    assert await client.get_systems() == {SYSTEM_ID: "TEST OWNER's System"}
    await client.session.close()


async def test_trusted_cookie_skips_2fa(fake: FakeAdt, base_url: str) -> None:
    """Sending the trust cookie makes the next login fully authorized."""
    client = await _trusted_client(fake, base_url)
    system = await client.get_system(SYSTEM_ID)
    assert system.unit_id == UNIT
    assert system.partition_ids == [PARTITION_ID]
    sensors = await client.get_sensors(system.sensor_ids)
    assert sensors[f"{UNIT}-1"].name == "Front Door"
    assert sensors[f"{UNIT}-2"].battery == 40
    assert sensors[f"{UNIT}-5257"].battery is None
    await client.session.close()


async def test_refused_login_is_not_retried(fake: FakeAdt, base_url: str) -> None:
    """A refused password is posted once, never again."""
    client = make_client(base_url, USERNAME, "wrong")
    with pytest.raises(AdtAuthError, match="login_fail"):
        await client.login()
    with pytest.raises(AdtAuthError):
        await client.login()
    assert fake.login_posts == 1
    await client.session.close()


async def test_expired_session_relogs_and_retries(fake: FakeAdt, base_url: str) -> None:
    """A 403 from an expired session logs in again and repeats the call once."""
    client = await _trusted_client(fake, base_url)
    posts = fake.login_posts
    fake.expire_all = True
    partition = await client.get_partition(PARTITION_ID)
    assert partition.state == PartitionState.ARMED_AWAY
    assert fake.login_posts == posts + 1
    await client.session.close()


async def test_commands_send_the_recorded_body(fake: FakeAdt, base_url: str) -> None:
    """disarm / armAway / armStay post the body the portal sends."""
    client = await _trusted_client(fake, base_url)
    p = await client.disarm(PARTITION_ID)
    assert p.state == PartitionState.DISARMED
    p = await client.arm_stay(PARTITION_ID)
    assert p.state == PartitionState.ARMED_STAY
    p = await client.arm_away(PARTITION_ID)
    assert p.state == PartitionState.ARMED_AWAY
    assert [c[0] for c in fake.commands] == ["disarm", "armStay", "armAway"]
    assert fake.commands[0][1] == {
        "forceBypass": False,
        "noEntryDelay": False,
        "silentArming": False,
        "nightArming": False,
        "selectiveBypass": False,
        "forceArm": False,
        "statePollOnly": False,
    }
    fake.command_status = 422
    with pytest.raises(AdtCommandError):
        await client.disarm(PARTITION_ID)
    await client.session.close()


async def test_websocket_endpoint(fake: FakeAdt, base_url: str) -> None:
    """The push URL carries f=1 and the token."""
    client = await _trusted_client(fake, base_url)
    assert await client.get_websocket_endpoint() == "ws://127.0.0.1:1/?f=1&auth=tok"
    await client.session.close()


def test_push_message_parse() -> None:
    """Device id is UnitId-DeviceId; junk is ignored."""
    msg = PushMessage.parse(
        '{"UnitId": 100000001, "DeviceId": 1, "EventType": 15, "EventValue": 0}'
    )
    assert msg is not None
    assert msg.device_id == "100000001-1"
    assert msg.event_type == 15
    assert PushMessage.parse("not json") is None
    assert PushMessage.parse('{"UnitId": 1}') is None


def test_reconnect_delay_range() -> None:
    """Waits stay between 5 s and 50 s, as the portal's client."""
    for attempt in range(1, 30):
        assert 5 <= reconnect_delay(attempt) <= 50


# ---- regressions for the 2026-12-07 review (Fable + Copilot)


async def test_command_200_not_taken_is_an_error(fake: FakeAdt, base_url: str) -> None:
    """A 200 whose reply does not want the target state is a refusal, not success."""
    client = await _trusted_client(fake, base_url)
    fake.command_ignored_desired = 3
    with pytest.raises(AdtCommandUnconfirmedError, match="desired state 3"):
        await client.disarm(PARTITION_ID)
    await client.session.close()


async def test_outage_html_does_not_relogin(fake: FakeAdt, base_url: str) -> None:
    """A 502 HTML page is a connection error; the password is not posted again."""
    client = await _trusted_client(fake, base_url)
    posts = fake.login_posts
    fake.api_html_status = 502
    for _ in range(3):
        with pytest.raises(AdtConnectionError):
            await client.get_partition(PARTITION_ID)
    assert fake.login_posts == posts
    await client.session.close()


async def test_command_on_html_reply_is_unconfirmed_and_not_resent(
    fake: FakeAdt, base_url: str
) -> None:
    """A command answered with something unreadable is not sent a second time."""
    client = await _trusted_client(fake, base_url)
    fake.api_html_status = 502
    with pytest.raises(AdtConnectionError):
        await client.disarm(PARTITION_ID)
    assert sum(path.endswith("/disarm") for path in fake.api_paths) == 1
    await client.session.close()


async def test_onsite_refusal_latches(fake: FakeAdt, base_url: str) -> None:
    """A login that does not end on /web/system is a refusal, and is not retried."""
    fake.refuse_onsite = True
    client = make_client(base_url, USERNAME, "wrong")
    with pytest.raises(AdtAuthError):
        await client.login()
    with pytest.raises(AdtAuthError):
        await client.login()
    assert fake.login_posts == 1
    await client.session.close()


async def test_login_5xx_backs_off_without_latching(
    fake: FakeAdt, base_url: str
) -> None:
    """An outage at login is not a refusal, and the next try waits."""
    fake.login_status = 503
    client = make_client(base_url, USERNAME, PASSWORD)
    with pytest.raises(AdtConnectionError):
        await client.login()
    with pytest.raises(AdtConnectionError, match="next attempt"):
        await client.login()
    assert fake.login_posts == 1
    await client.session.close()


async def test_concurrent_expiry_shares_one_login(fake: FakeAdt, base_url: str) -> None:
    """Two callers hitting one expired session cause one login, and both succeed."""
    client = await _trusted_client(fake, base_url)
    posts = fake.login_posts
    fake.expire_all = True
    fake.login_delay = 0.05
    results = await asyncio.gather(
        client.get_partition(PARTITION_ID), client.get_sensors([f"{UNIT}-1"])
    )
    assert results[0].state == PartitionState.ARMED_AWAY
    assert fake.login_posts == posts + 1
    await client.session.close()


@pytest.mark.parametrize("field", ["hasActiveAlarm", "desiredState", "state"])
async def test_partition_missing_field_is_an_error(
    fake: FakeAdt, base_url: str, field: str
) -> None:
    """A partition without its safety fields is never read as disarmed / no alarm."""
    client = await _trusted_client(fake, base_url)
    fake.partition_drop = [field]
    with pytest.raises(AdtConnectionError, match=field):
        await client.get_partition(PARTITION_ID)
    await client.session.close()


def test_reconnect_delay_never_overflows() -> None:
    """A day-long outage must not raise OverflowError."""
    assert 5 <= reconnect_delay(5000) <= 50


def test_describe_hides_the_token() -> None:
    """Handshake errors embed the URL with auth=<token>; describe() drops it."""
    err = aiohttp.WSServerHandshakeError(
        request_info=None, history=(), status=403, message="wss://x/?f=1&auth=SECRET"
    )
    assert "SECRET" not in describe(err)
    assert describe(err) == "WSServerHandshakeError 403"


# ---- round two


async def test_command_5xx_is_unconfirmed(fake: FakeAdt, base_url: str) -> None:
    """A gateway error after sending is 'unknown', not 'never reached ADT'."""
    client = await _trusted_client(fake, base_url)
    fake.command_status = 504
    with pytest.raises(AdtCommandUnconfirmedError):
        await client.arm_away(PARTITION_ID)
    await client.session.close()


async def test_expired_command_checks_before_resending(
    fake: FakeAdt, base_url: str
) -> None:
    """After a re-login the command is not re-sent if the panel already wants the target."""
    client = await _trusted_client(fake, base_url)
    fake.partition_state = 1  # someone disarmed it at the keypad meanwhile
    fake.expire_all = True
    p = await client.disarm(PARTITION_ID)
    assert p.state == PartitionState.DISARMED
    assert fake.commands == []
    await client.session.close()


async def test_expired_command_resent_once_when_not_applied(
    fake: FakeAdt, base_url: str
) -> None:
    """The live case: session gone, command not applied; it is sent again once."""
    client = await _trusted_client(fake, base_url)
    fake.expire_all = True
    p = await client.disarm(PARTITION_ID)
    assert p.state == PartitionState.DISARMED
    assert [c[0] for c in fake.commands] == ["disarm"]
    await client.session.close()


async def test_unrecorded_expiry_shape_recovers(fake: FakeAdt, base_url: str) -> None:
    """If expiry looks like 200 HTML, the third such reply forces one re-login."""
    client = await _trusted_client(fake, base_url)
    posts = fake.login_posts
    fake.expire_all = True
    fake.expired_as_html = True
    for _ in range(2):
        with pytest.raises(AdtConnectionError):
            await client.get_partition(PARTITION_ID)
    assert fake.login_posts == posts
    p = await client.get_partition(PARTITION_ID)
    assert p.state == PartitionState.ARMED_AWAY
    assert fake.login_posts == posts + 1
    await client.session.close()


def test_push_parse_odd_digits() -> None:
    """A digit string int() rejects does not kill the listener."""
    msg = PushMessage.parse('{"UnitId": 1, "DeviceId": 2, "EventType": "\u00b2"}')
    assert msg is not None
    assert msg.event_type is None


async def test_login_backoff_survives_a_new_client(
    fake: FakeAdt, base_url: str
) -> None:
    """HA retries a failed setup with a fresh client; it must still wait."""
    fake.login_status = 503
    first = make_client(base_url, USERNAME, PASSWORD)
    with pytest.raises(AdtConnectionError):
        await first.login()
    second = make_client(base_url, USERNAME, PASSWORD)
    with pytest.raises(AdtConnectionError, match="next attempt"):
        await second.login()
    assert fake.login_posts == 1
    await first.session.close()
    await second.session.close()


# ---- round three


async def test_command_refused_on_a_working_session_needs_no_login(
    fake: FakeAdt, base_url: str
) -> None:
    """403 to the command while the session still answers: refused, no login."""
    client = await _trusted_client(fake, base_url)
    posts = fake.login_posts
    fake.command_status = 403
    try:
        with pytest.raises(AdtCommandError, match="refused"):
            await client.disarm(PARTITION_ID)
        assert fake.login_posts == posts
    finally:
        await client.session.close()


async def test_command_rejected_twice_is_refused_with_one_login(
    fake: FakeAdt, base_url: str
) -> None:
    """Session expired: re-login, then 403 again: refused, and no second login."""
    client = await _trusted_client(fake, base_url)
    posts = fake.login_posts
    fake.expire_all = True
    fake.command_status = 403
    try:
        with pytest.raises(AdtCommandError, match="rejected again"):
            await client.disarm(PARTITION_ID)
        assert fake.login_posts == posts + 1
        # The fresh session still answers, so it is kept.
        assert await client.get_partition(PARTITION_ID)
        assert fake.login_posts == posts + 1
    finally:
        await client.session.close()


async def test_command_409_is_not_lost_trust(fake: FakeAdt, base_url: str) -> None:
    """Only a read's 409 means 2FA; a command's 409 is a refusal."""
    client = await _trusted_client(fake, base_url)
    fake.command_status = 409
    with pytest.raises(AdtCommandError):
        await client.disarm(PARTITION_ID)
    await client.session.close()


async def test_post_html_4xx_is_a_refusal(fake: FakeAdt, base_url: str) -> None:
    """A wrong code or a rejected command answered with an HTML 4xx is refused."""
    client = await _trusted_client(fake, base_url)
    fake.api_html_status = 400
    with pytest.raises(AdtCommandError):
        await client.disarm(PARTITION_ID)
    await client.session.close()


async def test_unexpected_reply_count_needs_an_unbroken_run(
    fake: FakeAdt, base_url: str
) -> None:
    """HTML, HTML, 502, HTML is not three in a row: no login."""
    client = await _trusted_client(fake, base_url)
    posts = fake.login_posts
    for status in (200, 200, 502, 200):
        fake.api_html_status = status
        with pytest.raises(AdtConnectionError):
            await client.get_partition(PARTITION_ID)
    assert fake.login_posts == posts
    await client.session.close()


async def test_login_backoff_grows(fake: FakeAdt, base_url: str) -> None:
    """Each failure in a row doubles the wait."""
    fake.login_status = 503
    client = make_client(base_url, USERNAME, PASSWORD)
    client._login_backoff = 0.05
    with pytest.raises(AdtConnectionError):
        await client.login()
    await asyncio.sleep(0.06)  # past the first wait (0.05 s)
    with pytest.raises(AdtConnectionError, match="login answered 503"):
        await client.login()
    await asyncio.sleep(0.06)  # not past the second (0.10 s)
    with pytest.raises(AdtConnectionError, match="next attempt"):
        await client.login()
    assert fake.login_posts == 2
    await client.session.close()


# ---- review of 2026-12-08: the push token runs out every 5 to 6 minutes (close 1008)


class _PushClient:
    """What PushListener uses of the client."""

    def __init__(self, session: aiohttp.ClientSession, url: str) -> None:
        self.session = session
        self.url = url

    async def get_websocket_endpoint(self) -> str:
        return self.url


async def _push_after_1008(
    monkeypatch: pytest.MonkeyPatch, healthy_after: float
) -> tuple[PushListener, list[bool], list[int]]:
    """Run a listener against a server that closes the first connection with 1008.

    Returns once the second connection is up: the listener, the statuses it reported
    and the reconnect waits it asked for.
    """
    connections = 0

    async def handler(request: web.Request) -> web.WebSocketResponse:
        nonlocal connections
        connections += 1
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        if connections == 1:
            await ws.close(code=push.TOKEN_REJECTED)
        else:
            await ws.send_str('{"UnitId": 1, "DeviceId": 2}')
            await ws.receive()
        return ws

    waits: list[int] = []

    def no_wait(attempt: int) -> float:
        waits.append(attempt)
        return 0

    monkeypatch.setattr(push, "HEALTHY_AFTER", healthy_after)
    monkeypatch.setattr(push, "reconnect_delay", no_wait)
    app = web.Application()
    app.router.add_get("/", handler)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    session = aiohttp.ClientSession()
    statuses: list[bool] = []
    second_up = asyncio.Event()

    def on_message(_message: PushMessage) -> None:
        second_up.set()

    listener = PushListener(
        _PushClient(session, str(server.make_url("/"))), on_message, statuses.append
    )
    task = asyncio.create_task(listener.run())
    try:
        async with asyncio.timeout(5):
            await second_up.wait()
        seen = list(statuses)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await session.close()
        await server.close()
    return listener, seen, waits


async def test_push_token_expiry_reconnects_at_once(
    socket_enabled: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 1008 on a connection that had stayed up is routine: no wait, still connected."""
    listener, statuses, waits = await _push_after_1008(monkeypatch, 0)
    assert statuses == [True]
    assert waits == []
    assert listener.failures == 0


async def test_push_token_rejected_at_once_backs_off(
    socket_enabled: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 1008 straight after connecting is a rejected token: count it and wait."""
    listener, statuses, waits = await _push_after_1008(monkeypatch, 120)
    assert statuses == [True, False, True]
    assert waits == [1]
    assert listener.failures == 1
