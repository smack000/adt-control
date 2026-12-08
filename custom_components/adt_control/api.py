"""Async client for ADT Control (control.adt.com).

ADT publishes no API for ADT Control. The portal is Alarm.com's customer site under ADT
branding, and this client calls the same JSON:API endpoints its Ember app does. Every
REST call goes to control.adt.com; only the push websocket is on webskt.alarm.com
(see ``websocket.py``). Endpoints and the evidence for each are in ``docs/api.md``.

Auth, as confirmed from a plain HTTP client on 2026-12-07:

* ``POST /login.asp`` with the form the www.adt.com login page sends, then a chain of
  302s on control.adt.com ending at ``/web/system/`` (trusted device) or
  ``/web/system-install/`` (2FA pending), with an ``afg`` cookie set.
* Every ``/web/api`` call needs the session cookies plus the header
  ``ajaxrequestuniquekey`` = the ``afg`` cookie. Without it: 403 NotAllowed.
* An untrusted device gets a session whose data calls answer **409** until 2FA is done:
  send a code, verify it, then trust the device. The ``twoFactorAuthenticationId``
  cookie set at login is the device's id; once trusted, sending it on later logins
  skips 2FA. The trust call sets no cookie of its own.

**A login that does not end that way is treated as a refused password**, and that
password is never posted again: what ADT answers to a wrong password has not been
recorded, so the client errs toward not locking the account. Network errors and 5xx
answers are not refusals.

**Re-login happens only on evidence the session ended**: 401, 403, or a redirect.
Anything else unexpected (5xx, an HTML page) is a connection error, so an ADT outage
does not turn into a password POST per poll. Concurrent callers that see the same
expired session share one re-login. A command is re-sent after a re-login only when
the first attempt was refused that way, i.e. never reached the panel.

This module has no Home Assistant imports so it can be split into its own package.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import IntEnum, IntFlag
import logging
from typing import Any, NoReturn
from urllib.parse import unquote, urljoin, urlsplit

import aiohttp
from yarl import URL

_LOGGER = logging.getLogger(__name__)

BASE_URL = "https://control.adt.com"
LOGIN_FOLDER = "https://www.adt.com/control-login"
TRUST_COOKIE = "twoFactorAuthenticationId"
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30)
# control.adt.com's login and API answer a browser User-Agent; the www.adt.com front
# page answers anything else with 403 (Akamai). The client never calls www.adt.com.
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
JSONAPI = "application/vnd.api+json"
TFA_PATH = "/web/api/engines/twoFactorAuthentication/twoFactorAuthentications"
MAX_REDIRECTS = 10
# Where a successful login lands (trusted, and 2FA pending).
LOGIN_LANDING_PREFIX = "/web/system"
# After a failed login attempt, wait this long before another (seconds).
LOGIN_BACKOFF = 60.0
# The back-off doubles with each failure in a row, up to this (seconds).
MAX_LOGIN_BACKOFF = 1800.0
_REDIRECTS = (301, 302, 303, 307, 308)


class PartitionState(IntEnum):
    """``devices/partition`` state. 3 and 1 observed live; 2 and 4 by Alarm.com's enum."""

    UNKNOWN = 0
    DISARMED = 1
    ARMED_STAY = 2
    ARMED_AWAY = 3
    ARMED_NIGHT = 4


KNOWN_PARTITION_STATES = frozenset(s for s in PartitionState if s)


class SensorState(IntEnum):
    """``devices/sensor`` state, by Alarm.com's enum. 1 and 3 observed on the first system tested."""

    UNKNOWN = 0
    CLOSED = 1
    OPEN = 2
    IDLE = 3
    ACTIVE = 4
    DRY = 5
    WET = 6


class SensorType(IntEnum):
    """``devices/sensor`` deviceType values seen on the first system tested (2026-12-07)."""

    GENERIC = 0
    CONTACT = 1
    MOTION = 2
    SMOKE_HEAT = 5
    CO = 6
    PANIC = 9
    KEYPAD = 10
    GLASS_BREAK = 19
    IMAGE_SENSOR = 91


class TwoFactorType(IntFlag):
    """Bits of ``enabledTwoFactorTypes``. SMS = 2 confirmed (2026-12-07)."""

    APP = 1
    SMS = 2
    EMAIL = 4


class EventType(IntEnum):
    """Websocket ``EventType`` values, from the portal's own enum."""

    CLOSED = 0
    ALARM = 1
    DISARMED = 8
    ARMED_STAY = 9
    ARMED_AWAY = 10
    BYPASSED = 13
    OPENED = 15
    AUXILIARY_PANIC = 17
    POLICE_PANIC = 22
    END_OF_BYPASS = 35
    PENDING_ALARM = 62
    ARMED_NIGHT = 113
    ALARM_CANCELLED = 238


class AdtError(Exception):
    """Base error."""


class AdtConnectionError(AdtError):
    """control.adt.com could not be reached or answered something unexpected."""


class AdtCommandUnconfirmedError(AdtConnectionError):
    """A command was sent but it is unknown whether the panel acted on it."""


class AdtAuthError(AdtError):
    """control.adt.com did not accept the login."""


class AdtTwoFactorRequiredError(AdtAuthError):
    """The login worked but this device is not trusted: 2FA has to be done again."""


class AdtCommandError(AdtError):
    """The panel refused a command."""


class _SessionExpired(Exception):
    """Internal: the session ended (401, 403, redirect); safe to log in and retry."""


class _ReloggedIn(Exception):
    """Internal: a command's session had ended; logged in again, command NOT re-sent."""


class _PathRefused(AdtConnectionError):
    """Internal: a 401/403/redirect from one path while the session still works."""


class _UnexpectedReply(AdtConnectionError):
    """A GET answered below 400 with something that is not JSON."""


# GET replies in a row that are not JSON before the session is presumed dead. What an
# expired session answers to an API call has not been recorded; only 401/403/redirect
# are handled directly.
UNEXPECTED_BEFORE_RELOGIN = 3


def _int(a: dict[str, Any], key: str) -> int:
    value = a.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise AdtConnectionError(f"field {key!r} missing or not an integer")
    return value


def _bool(a: dict[str, Any], key: str) -> bool:
    value = a.get(key)
    if not isinstance(value, bool):
        raise AdtConnectionError(f"field {key!r} missing or not a boolean")
    return value


@dataclass
class Partition:
    """An alarm partition."""

    id: str
    name: str
    state: int
    desired_state: int
    has_active_alarm: bool
    is_malfunctioning: bool
    raw: dict[str, Any] = field(repr=False, default_factory=dict)

    @classmethod
    def from_resource(cls, res: Any) -> Partition:
        """Build from a JSON:API resource object.

        The safety-relevant fields are required. A payload without them must never be
        read as "disarmed" or "no alarm".
        """
        try:
            a = res["attributes"]
            pid = str(res["id"])
        except (KeyError, TypeError) as err:
            raise AdtConnectionError("partition payload is not a resource") from err
        if not isinstance(a, dict):
            raise AdtConnectionError("partition attributes are not an object")
        return cls(
            id=pid,
            name=str(a.get("description") or "Panel"),
            state=_int(a, "state"),
            desired_state=_int(a, "desiredState"),
            has_active_alarm=_bool(a, "hasActiveAlarm"),
            is_malfunctioning=bool(a.get("isMalfunctioning")),
            raw=a,
        )


@dataclass
class Sensor:
    """A zone: contact, motion, smoke, CO, glass break, ..."""

    id: str
    name: str
    device_type: int
    state: int | None
    is_bypassed: bool
    is_malfunctioning: bool
    battery: int | None
    raw: dict[str, Any] = field(repr=False, default_factory=dict)

    @classmethod
    def from_resource(cls, res: Any) -> Sensor:
        """Build from a JSON:API resource object. A missing state stays None."""
        try:
            a = res["attributes"]
            sid = str(res["id"])
        except (KeyError, TypeError) as err:
            raise AdtConnectionError("sensor payload is not a resource") from err
        if not isinstance(a, dict):
            raise AdtConnectionError("sensor attributes are not an object")
        state = a.get("state")
        battery = a.get("batteryLevelNull")
        dtype = a.get("deviceType")
        return cls(
            id=sid,
            name=str(a.get("description") or sid),
            device_type=dtype if isinstance(dtype, int) else -1,
            state=state
            if isinstance(state, int) and not isinstance(state, bool)
            else None,
            is_bypassed=bool(a.get("isBypassed")),
            is_malfunctioning=bool(a.get("isMalfunctioning")),
            battery=battery if isinstance(battery, int) else None,
            raw=a,
        )


@dataclass
class System:
    """A system (one ADT account can have several; the first one tested has one)."""

    id: str
    name: str
    unit_id: int
    partition_ids: list[str]
    sensor_ids: list[str]


@dataclass
class TwoFactorInfo:
    """The account's 2FA record for this session."""

    identity_id: str
    enabled: TwoFactorType
    device_trusted: bool


def _rel_ids(res: dict[str, Any], name: str) -> list[str]:
    data = (res.get("relationships", {}).get(name) or {}).get("data") or []
    return [str(d["id"]) for d in data]


def _raise_for_reply(method: str, path: str, status: int, body: Any) -> NoReturn:
    """Classify a reply that is not a usable JSON object, or is an error status."""
    is_post = method != "GET"
    if not isinstance(body, dict):
        if is_post and 400 <= status < 500:
            raise AdtCommandError(f"{path}: {status}, reply not JSON")
        if is_post:
            # The request reached ADT; whether the panel acted is unknown.
            raise AdtCommandUnconfirmedError(
                f"{method} {path}: {status}, reply not JSON"
            )
        if status < 400:
            raise _UnexpectedReply(f"{method} {path}: {status}, reply not JSON")
        raise AdtConnectionError(f"{method} {path}: {status}, reply not JSON")
    if status >= 400:
        errors = body.get("errors")
        detail = ""
        if isinstance(errors, list) and errors and isinstance(errors[0], dict):
            detail = str(errors[0].get("detail", ""))[:80]
        if is_post and status < 500:
            raise AdtCommandError(f"{path}: {status} {detail}".strip())
        if is_post:
            raise AdtCommandUnconfirmedError(f"{path}: {status} {detail}".strip())
        raise AdtConnectionError(f"{method} {path}: {status} {detail}".strip())
    raise AdtConnectionError(f"{method} {path}: {status}")  # not reached


# (time of last failed login, failures in a row) per (site, username), shared by every
# client in the process: HA retries a failed setup with a new client, which must not
# skip the back-off.
_LOGIN_FAILURES: dict[tuple[str, str], tuple[float, int]] = {}


class AdtControlClient:
    """One ADT Control login."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        username: str,
        password: str,
        trust_cookie: str | None = None,
        *,
        base_url: str = BASE_URL,
        on_trust_cookie: Callable[[str], None] | None = None,
        login_backoff: float = LOGIN_BACKOFF,
    ) -> None:
        """Initialize. The session must have its own cookie jar."""
        self.session = session
        self.username = username
        self._password = password
        self.trust_cookie = trust_cookie
        self.base_url = base_url.rstrip("/")
        base = urlsplit(self.base_url)
        self._origin = (base.scheme, base.netloc)
        self.on_trust_cookie = on_trust_cookie
        self._login_backoff = login_backoff
        self._login_lock = asyncio.Lock()
        # Bumped by every completed login. A caller that saw the session expire passes
        # the generation it used; if a login has happened since, it just retries.
        self._generation = 0
        self._logged_in = False
        # Set when a login was refused: never post the same password again.
        self._auth_failed = False
        self.identity_id: str | None = None
        self.selected_system_id: str | None = None
        self.two_factor: TwoFactorInfo | None = None
        self._login_trust: str | None = None
        self._unexpected_replies = 0

    # ------------------------------------------------------------------ login

    def _cookie(self, name: str) -> str | None:
        # afg is set twice during login (hops 1 and 4) on the same path; the jar holds
        # one per (domain, path), so prefer the one on "/" and fall back to any.
        fallback = None
        for cookie in self.session.cookie_jar:
            if cookie.key == name:
                if cookie["path"] in ("", "/"):
                    return cookie.value
                fallback = cookie.value
        return fallback

    def _same_origin(self, url: str) -> bool:
        parts = urlsplit(url)
        return (parts.scheme, parts.netloc) == self._origin

    async def login(self) -> TwoFactorInfo:
        """Log in. Returns the 2FA record."""
        async with self._login_lock:
            return await self._login()

    async def _relogin(self, seen_generation: int) -> None:
        """Log in again unless another caller already did since ``seen_generation``."""
        async with self._login_lock:
            if self._generation != seen_generation and self._logged_in:
                return
            await self._login()

    def _note_login_failure(self) -> None:
        """Start (or lengthen) the back-off before the password is posted again."""
        key = (self.base_url, self.username)
        _, count = _LOGIN_FAILURES.get(key, (0.0, 0))
        _LOGIN_FAILURES[key] = (asyncio.get_running_loop().time(), count + 1)

    def _login_wait(self) -> float:
        """Seconds until the next login may be tried; 0 if now."""
        at, count = _LOGIN_FAILURES.get((self.base_url, self.username), (0.0, 0))
        if not count:
            return 0.0
        backoff = min(self._login_backoff * 2 ** min(count - 1, 16), MAX_LOGIN_BACKOFF)
        return max(at + backoff - asyncio.get_running_loop().time(), 0.0)

    async def _login(self) -> TwoFactorInfo:
        if self._auth_failed:
            raise AdtAuthError(
                "login was refused earlier; not retrying the same password"
            )
        if (wait := self._login_wait()) > 0:
            raise AdtConnectionError(f"last login failed; next attempt in {wait:.0f} s")
        self._logged_in = False
        try:
            info = await self._do_login()
        except AdtAuthError:
            raise
        except AdtError:
            self._note_login_failure()
            raise
        _LOGIN_FAILURES.pop((self.base_url, self.username), None)
        self._generation += 1
        self._logged_in = True
        return info

    def _refused(self, reason: str) -> AdtAuthError:
        self._auth_failed = True
        return AdtAuthError(f"login refused ({reason})")

    async def _do_login(self) -> TwoFactorInfo:
        self.session.cookie_jar.clear()
        if self.trust_cookie:
            self.session.cookie_jar.update_cookies(
                {TRUST_COOKIE: self.trust_cookie}, URL(self.base_url)
            )
        form = {
            "JavaScriptTest": "1",
            "cookieTest": "1",
            "loginFolder": LOGIN_FOLDER,
            "login": self.username,
            "password": self._password,
            "remember_me": "on",
            "submit_banner_form": "Login",
        }
        headers = {
            "User-Agent": USER_AGENT,
            "Origin": "https://www.adt.com",
            "Referer": "https://www.adt.com/",
        }
        url = f"{self.base_url}/login.asp"
        # The trust cookie as the server set it during this login. Read from the
        # responses, not the jar: the jar may hold the pre-seeded copy on another path.
        seen_trust: str | None = None
        try:
            resp = await self.session.post(
                url,
                data=form,
                headers=headers,
                allow_redirects=False,
                timeout=REQUEST_TIMEOUT,
            )
            try:
                for _ in range(MAX_REDIRECTS):
                    if (morsel := resp.cookies.get(TRUST_COOKIE)) is not None:
                        seen_trust = morsel.value
                    if resp.status not in _REDIRECTS:
                        break
                    url = urljoin(str(resp.url), resp.headers.get("Location", ""))
                    resp.release()
                    if not self._same_origin(url):
                        # The one refusal shape seen in the portal's own code: back to
                        # the www.adt.com login page, with a reason in ``m``.
                        raise self._refused(
                            dict(URL(url).query).get("m") or "redirected off-site"
                        )
                    resp = await self.session.get(
                        url,
                        headers=headers,
                        allow_redirects=False,
                        timeout=REQUEST_TIMEOUT,
                    )
            finally:
                resp.release()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise AdtConnectionError(f"login failed: {type(err).__name__}") from err

        if resp.status >= 500:
            raise AdtConnectionError(f"login answered {resp.status}")
        if (
            resp.status != 200
            or not resp.url.path.startswith(LOGIN_LANDING_PREFIX)
            or not self._cookie("afg")
        ):
            # Not the recorded success shape. Unrecorded, so treat it as a refusal
            # rather than risk posting a wrong password again and again.
            raise self._refused(f"ended at {resp.status} {resp.url.path}")

        await self._read_identity()
        info = await self._read_two_factor()

        self._login_trust = seen_trust or self._cookie(TRUST_COOKIE)
        new_trust = self._login_trust
        if info.device_trusted and new_trust and new_trust != self.trust_cookie:
            # Only a cookie the server says is trusted replaces the stored one.
            self.trust_cookie = new_trust
            if self.on_trust_cookie:
                self.on_trust_cookie(new_trust)
        self.two_factor = info
        return info

    async def _read_identity(self) -> None:
        try:
            ident = await self._call("GET", "/web/api/identities")
            res = ident["data"][0] if isinstance(ident["data"], list) else ident["data"]
            self.identity_id = str(res["id"])
            sel = (res.get("relationships", {}).get("selectedSystem") or {}).get("data")
            self.selected_system_id = str(sel["id"]) if sel else None
        except (KeyError, IndexError, TypeError, AttributeError) as err:
            raise AdtConnectionError("identities payload not understood") from err
        except _SessionExpired as err:
            raise AdtConnectionError("session rejected straight after login") from err

    # --------------------------------------------------------------- requests

    def _api_headers(self) -> dict[str, str]:
        return {
            "User-Agent": USER_AGENT,
            "Accept": JSONAPI,
            "ajaxrequestuniquekey": unquote(self._cookie("afg") or ""),
        }

    async def _call(
        self, method: str, path: str, json: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """One HTTP call. Raises _SessionExpired only on 401, 403 or a redirect."""
        try:
            async with self.session.request(
                method,
                f"{self.base_url}{path}",
                json=json,
                headers=self._api_headers(),
                allow_redirects=False,
                timeout=REQUEST_TIMEOUT,
            ) as resp:
                status = resp.status
                if status in (401, 403) or status in _REDIRECTS:
                    raise _SessionExpired(status)
                if status == 409 and method == "GET":
                    # Recorded for reads only. A 409 to a POST is handled below by
                    # status like any other 4xx; the next poll still sees lost trust.
                    raise AdtTwoFactorRequiredError(
                        "data call answered 409: 2FA required"
                    )
                body: Any = None
                if "json" in resp.headers.get("Content-Type", ""):
                    try:
                        body = await resp.json(content_type=None)
                    except ValueError:
                        body = None
        except (aiohttp.ClientError, TimeoutError) as err:
            unsure = method != "GET"
            cls = AdtCommandUnconfirmedError if unsure else AdtConnectionError
            raise cls(f"{method} {path}: {type(err).__name__}") from err

        if not isinstance(body, dict) or status >= 400:
            _raise_for_reply(method, path, status, body)
        return body

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        resend: bool = True,
    ) -> dict[str, Any]:
        """Call a /web/api endpoint; log in again and retry once if the session ended.

        With ``resend=False`` (commands) the call is not repeated after the re-login:
        ``_ReloggedIn`` is raised so the caller can first check whether it took effect.
        """
        if not self._logged_in:
            await self._relogin(self._generation)
        generation = self._generation
        try:
            body = await self._call(method, path, json)
        except _SessionExpired as first:
            # Only a dead session is worth a login. If the session still answers,
            # this path refuses it: no password is posted and the session is kept.
            # Unless another caller logged in since this request went out: then the
            # 403 is the old session's, and the request is retried on the new one.
            if self._generation == generation and await self._session_alive():
                raise _PathRefused(
                    f"{method} {path} answered {first} on a working session"
                ) from first
            _LOGGER.debug("%s %s answered %s; logging in again", method, path, first)
        except _UnexpectedReply:
            self._unexpected_replies += 1
            if self._unexpected_replies < UNEXPECTED_BEFORE_RELOGIN:
                raise
            _LOGGER.debug(
                "%s unexpected replies in a row; logging in again",
                self._unexpected_replies,
            )
        except AdtError:
            self._unexpected_replies = 0  # only an unbroken run of them counts
            raise
        else:
            self._unexpected_replies = 0
            return body
        self._unexpected_replies = 0
        await self._relogin(generation)
        if not resend:
            raise _ReloggedIn
        try:
            return await self._call(method, path, json)
        except _SessionExpired as err:
            if await self._session_alive():
                # The login did not help this path. Back off before the next
                # login, so a flaky probe cannot post the password every call.
                self._note_login_failure()
                raise _PathRefused(
                    f"{method} {path} answered {err} on a fresh session"
                ) from err
            self._session_rejected()
            raise AdtConnectionError(
                f"{method} {path}: same reply after re-login"
            ) from err
        except _UnexpectedReply as err:
            # A fresh session that gets the same answer: the login did not help. Back
            # off before posting the password again.
            self._session_rejected()
            raise AdtConnectionError(
                f"{method} {path}: same reply after re-login"
            ) from err

    async def _session_alive(self) -> bool:
        """Whether the session still answers, by reading the identities record.

        One GET, no password. Anything but a good reply counts as dead, so an
        expired session still logs in again as before.
        """
        if not self._logged_in:
            return False
        try:
            doc = await self._call("GET", "/web/api/identities")
            data = doc["data"]
            res = data[0] if isinstance(data, list) else data
            # Only this login's own identity counts: an empty or anonymous 200
            # from a dead session must still lead to a login.
            return str(res["id"]) == str(self.identity_id)
        except (_SessionExpired, AdtError, KeyError, IndexError, TypeError):
            return False

    def _session_rejected(self) -> None:
        self._note_login_failure()
        self._logged_in = False

    # -------------------------------------------------------------------- 2FA

    async def _read_two_factor(self) -> TwoFactorInfo:
        try:
            doc = await self._call("GET", f"{TFA_PATH}/{self.identity_id}")
            a = doc["data"]["attributes"]
            enabled = int(a.get("enabledTwoFactorTypes") or 0)
        except (KeyError, TypeError, ValueError, AttributeError) as err:
            raise AdtConnectionError("2FA record not understood") from err
        except _SessionExpired as err:
            raise AdtConnectionError("session rejected straight after login") from err
        return TwoFactorInfo(
            identity_id=str(self.identity_id),
            enabled=TwoFactorType(enabled),
            # Strictly a JSON true: a stringly "false" must not count as trusted.
            device_trusted=a.get("isCurrentDeviceTrusted") is True,
        )

    async def _tfa_post(self, action: str, body: dict[str, Any] | None) -> None:
        try:
            await self._call("POST", f"{TFA_PATH}/{self.identity_id}/{action}", body)
        except _SessionExpired as err:
            raise AdtConnectionError(f"{action}: session rejected") from err

    async def send_two_factor_code(self, method: TwoFactorType) -> None:
        """Send a one-time code by SMS or email."""
        action = {
            TwoFactorType.SMS: "sendTwoFactorAuthenticationCodeViaSms",
            TwoFactorType.EMAIL: "sendTwoFactorAuthenticationCodeViaEmail",
        }[method]
        await self._tfa_post(action, {"isResend": False})

    async def verify_two_factor_code(self, code: str, method: TwoFactorType) -> None:
        """Check the code. Raises AdtCommandError if it is wrong."""
        await self._tfa_post(
            "verifyTwoFactorCode", {"code": code, "typeOf2FA": int(method)}
        )

    async def trust_device(self, name: str) -> str:
        """Trust this device; returns the cookie value to send on later logins."""
        await self._tfa_post("trustTwoFactorDevice", {"deviceName": name})
        cookie = self._login_trust or self._cookie(TRUST_COOKIE)
        if not cookie:
            raise AdtConnectionError("no twoFactorAuthenticationId cookie to keep")
        self.trust_cookie = cookie
        return cookie

    # ------------------------------------------------------------------- data

    async def get_systems(self) -> dict[str, str]:
        """System id -> name for every system on the login."""
        doc = await self._request("GET", "/web/api/systems/availableSystemItems")
        try:
            return {
                str(d["id"]): str(d["attributes"].get("name") or d["id"])
                for d in doc["data"]
            }
        except (KeyError, TypeError, AttributeError) as err:
            raise AdtConnectionError("system list not understood") from err

    async def get_system(self, system_id: str) -> System:
        """The system and the ids of its partitions and sensors."""
        doc = await self._request("GET", f"/web/api/systems/systems/{system_id}")
        try:
            res = doc["data"]
            a = res["attributes"]
            if str(res["id"]) != str(system_id):
                raise AdtConnectionError("asked for one system, got another")
            return System(
                id=str(res["id"]),
                name=str(a.get("description") or res["id"]),
                unit_id=int(a["unitId"]),
                partition_ids=_rel_ids(res, "partitions"),
                sensor_ids=_rel_ids(res, "sensors"),
            )
        except (KeyError, TypeError, ValueError, AttributeError) as err:
            raise AdtConnectionError("system payload not understood") from err

    async def get_partition(self, partition_id: str) -> Partition:
        """One partition."""
        doc = await self._request("GET", f"/web/api/devices/partitions/{partition_id}")
        partition = Partition.from_resource(doc.get("data"))
        if partition.id != partition_id:
            raise AdtConnectionError("asked for one partition, got another")
        return partition

    async def get_sensors(self, sensor_ids: list[str]) -> dict[str, Sensor]:
        """Sensors by id, in one call."""
        if not sensor_ids:
            return {}
        query = "&".join(f"ids%5B%5D={sid}" for sid in sensor_ids)
        doc = await self._request("GET", f"/web/api/devices/sensors?{query}")
        data = doc.get("data")
        if not isinstance(data, list):
            raise AdtConnectionError("sensor list not understood")
        return {s.id: s for s in (Sensor.from_resource(r) for r in data)}

    async def get_websocket_endpoint(self) -> str:
        """URL to open for push: ``{endpoint}?f=1&auth={token}``. Never log it."""
        doc = await self._request("GET", "/web/api/websockets/token")
        try:
            return f"{doc['metaData']['endpoint']}?f=1&auth={doc['value']}"
        except (KeyError, TypeError, AttributeError) as err:
            raise AdtConnectionError("websocket token not understood") from err

    # --------------------------------------------------------------- commands

    async def _partition_command(
        self, partition_id: str, action: str, target: PartitionState, **options: bool
    ) -> Partition:
        # The portal sends this whole body for disarm and arm alike (recorded 2026-12-07).
        body = {
            "forceBypass": False,
            "noEntryDelay": False,
            "silentArming": False,
            "nightArming": False,
            "selectiveBypass": False,
            "forceArm": False,
            "statePollOnly": False,
            **options,
        }
        path = f"/web/api/devices/partitions/{partition_id}/{action}"
        try:
            doc = await self._request("POST", path, json=body, resend=False)
        except _PathRefused as err:
            raise AdtCommandError(f"{action}: refused ({err})") from err
        except _ReloggedIn:
            # The session had ended (401/403/redirect). The one live case did not apply
            # the command, but check before sending it again rather than assume.
            try:
                current = await self.get_partition(partition_id)
            except AdtAuthError:
                raise
            except AdtError as err:
                raise AdtCommandUnconfirmedError(
                    f"{action}: could not read the panel after re-login"
                ) from err
            # Skip the re-send only when the panel is already settled in the target
            # state. A disarm also cancels an active alarm on a disarmed panel, so it
            # must still go out then.
            if (
                current.desired_state == target
                and current.state == target
                and not current.has_active_alarm
            ):
                return current
            try:
                doc = await self._call("POST", path, body)
            except _SessionExpired as err:
                # Rejected by a fresh session too: not allowed, and no further login.
                # The session is kept if it still answers: only this command refused.
                if await self._session_alive():
                    self._note_login_failure()
                else:
                    self._session_rejected()
                raise AdtCommandError(
                    f"{action}: rejected again after re-login ({err})"
                ) from err
        try:
            partition = Partition.from_resource(doc.get("data"))
        except AdtConnectionError as err:
            raise AdtCommandUnconfirmedError(f"{action}: reply not understood") from err
        if partition.id != partition_id:
            raise AdtCommandUnconfirmedError(
                f"{action}: reply is for another partition"
            )
        if partition.desired_state != target:
            # A 200 is not acceptance: only a reply that now wants the target state is.
            # Worded as unconfirmed: the reply might lag (armStay is unverified live).
            raise AdtCommandUnconfirmedError(
                f"{action}: reply shows desired state {partition.desired_state}, not {int(target)}"
            )
        return partition

    async def disarm(self, partition_id: str) -> Partition:
        """Disarm. Returns the partition as the reply reports it."""
        return await self._partition_command(
            partition_id, "disarm", PartitionState.DISARMED
        )

    async def arm_away(self, partition_id: str, **options: bool) -> Partition:
        """Arm away (exercised live 2026-12-07)."""
        return await self._partition_command(
            partition_id, "armAway", PartitionState.ARMED_AWAY, **options
        )

    async def arm_stay(self, partition_id: str, **options: bool) -> Partition:
        """Arm stay (same shape as armAway in the portal's JS; not exercised live)."""
        return await self._partition_command(
            partition_id, "armStay", PartitionState.ARMED_STAY, **options
        )
