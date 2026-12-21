"""Push updates from ADT Control's websocket.

The portal opens ``wss://webskt.alarm.com:8443/?f=1&auth=<token>`` with a token from
``GET /web/api/websockets/token`` on control.adt.com (Jack chose poll + websocket,
2026-12-07; this is the only connection to an alarm.com host). Behaviour copied from
the portal's own client (``chunk.8c47…``, ``socketConnect`` / ``handleMessage``):

* close code 1008 = token rejected: fetch a new one. Seen live (2026-12-08): the
  server closes every connection this way after 5 to 6 minutes, so it is how a token
  runs out, not a fault;
* other closes: reconnect after a random wait that grows from 5 s to 50 s;
* each message is JSON with ``UnitId`` and ``DeviceId``; the device id used everywhere
  else is ``"{UnitId}-{DeviceId}"``.

Differences from the portal, on review: the back-off also applies to repeated 1008s (a
token that is always rejected must not loop every few seconds), and it resets only after
a connection stayed up for a while. A 1008 on a connection that did stay up is the
routine case: reconnect at once with a new token, and stay "connected" meanwhile. The
URL carries the token, so neither it nor an exception that embeds it is ever logged.

No Home Assistant imports.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import json
import logging
import random
from typing import Any

import aiohttp

from .api import AdtAuthError, AdtControlClient, AdtError

_LOGGER = logging.getLogger(__name__)

TOKEN_REJECTED = 1008
# A connection that stayed open this long resets the back-off (seconds).
HEALTHY_AFTER = 120.0
# Failed attempts in a row before the problem is logged as a warning.
WARN_AFTER = 5


@dataclass
class PushMessage:
    """One websocket message, reduced to what the integration uses."""

    device_id: str
    event_type: int | None
    raw: dict[str, Any]

    @property
    def is_device_event(self) -> bool:
        """An ``event`` message (a device's own event), not a ``monitoringEvent``.

        Both carry ``EventType``; only an event has ``EventDateUtc`` (seen live on every
        door event, 2026-12-21) and only a monitoring event has ``CorrelatedEventId``.
        """
        return "EventDateUtc" in self.raw and "CorrelatedEventId" not in self.raw

    @classmethod
    def parse(cls, text: str) -> PushMessage | None:
        """Parse a frame; None if it is not a device message."""
        try:
            data = json.loads(text)
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        unit, device = data.get("UnitId"), data.get("DeviceId")
        if unit in (None, "") or device in (None, ""):
            return None
        event = data.get("EventType")
        try:
            event_type = int(event) if isinstance(event, (int, str)) else None
        except ValueError:
            event_type = None
        return cls(device_id=f"{unit}-{device}", event_type=event_type, raw=data)


def reconnect_delay(attempt: int) -> float:
    """Seconds before reconnect attempt ``attempt`` (1-based), as the portal computes it.

    The exponent is capped first: past ~20 attempts the portal's formula is at its 50 s
    ceiling anyway, and an uncapped ``1.5 ** n`` overflows after about a day of outage.
    """
    attempt = min(max(attempt, 1), 20)
    t = min(1.5 ** (attempt - 5) + 10, 50) - 5
    return max(random.random() * t + 5, 5)


def describe(err: BaseException) -> str:
    """An error without anything that could carry the token (handshake errors embed the URL)."""
    status = getattr(err, "status", None)
    return f"{type(err).__name__}{f' {status}' if status else ''}"


class PushListener:
    """Keeps one websocket open and hands each message to a callback.

    Run ``run()`` as a task owned by whoever starts it; cancelling that task stops it.
    """

    def __init__(
        self,
        client: AdtControlClient,
        on_message: Callable[[PushMessage], Awaitable[None] | None],
        on_status: Callable[[bool], None] | None = None,
    ) -> None:
        """Initialize."""
        self._client = client
        self._on_message = on_message
        self._on_status = on_status
        self.connected = False
        self.failures = 0

    def _set_connected(self, value: bool) -> None:
        if value != self.connected:
            self.connected = value
            if self._on_status:
                try:
                    self._on_status(value)
                except Exception as err:
                    _LOGGER.warning("push: status callback failed (%s)", describe(err))

    async def run(self) -> None:
        """Keep reconnecting until cancelled."""
        loop = asyncio.get_running_loop()
        try:
            while True:
                opened_at: float | None = None
                expired = False
                try:
                    url = await self._client.get_websocket_endpoint()
                    async with self._client.session.ws_connect(url, heartbeat=60) as ws:
                        opened_at = loop.time()
                        self._set_connected(True)
                        await self._listen(ws)
                        reason = f"closed with {ws.close_code}"
                        expired = ws.close_code == TOKEN_REJECTED
                except AdtAuthError as err:
                    # The poll raises reauth; push just keeps backing off meanwhile.
                    reason = f"auth: {describe(err)}"
                except (AdtError, aiohttp.ClientError, TimeoutError) as err:
                    reason = describe(err)
                except Exception as err:
                    reason = f"unexpected {describe(err)}"
                if opened_at is not None and loop.time() - opened_at >= HEALTHY_AFTER:
                    self.failures = 0
                    if expired:
                        # The token ran out. Not a failure: no wait, and the status
                        # stays "connected" unless the reconnect itself fails.
                        _LOGGER.debug(
                            "push: token expired, reconnecting with a new one"
                        )
                        continue
                self._set_connected(False)
                self.failures += 1
                log = _LOGGER.warning if self.failures == WARN_AFTER else _LOGGER.debug
                log(
                    "push: connection lost (%s), %s failures in a row",
                    reason,
                    self.failures,
                )
                await asyncio.sleep(reconnect_delay(self.failures))
        finally:
            self._set_connected(False)

    async def _listen(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        async for msg in ws:
            if msg.type is aiohttp.WSMsgType.TEXT:
                parsed = PushMessage.parse(msg.data)
                if parsed is None:
                    continue
                try:
                    result = self._on_message(parsed)
                    if asyncio.iscoroutine(result):
                        await result
                except Exception as err:
                    _LOGGER.warning(
                        "push: handler failed for device %s (%s)",
                        parsed.device_id,
                        describe(err),
                    )
            elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                break
