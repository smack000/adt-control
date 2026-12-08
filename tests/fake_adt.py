"""A local stand-in for control.adt.com, shaped on what was recorded 2026-12-07.

Ids and names are made up; the shapes are the recorded ones.
"""

from __future__ import annotations

import asyncio
from typing import Any

from aiohttp import web

UNIT = 100000001
SYSTEM_ID = "10000001"
PARTITION_ID = f"{UNIT}-127"
IDENTITY_ID = "999"
USERNAME = "owner"
PASSWORD = "hunter2"
CODE = "123456"

SENSORS: list[tuple[int, str, int, int, int | None]] = [
    # (device id, name, deviceType, state, battery)
    (1, "Front Door", 1, 1, 100),
    (2, "Back Door", 1, 1, 40),
    (7, "Back Motion", 2, 3, 100),
    (3, "1ST FLOOR SMK", 5, 1, 100),
    (11, "1ST FLOOR Heat", 5, 1, 100),
    (4, "1ST FLOOR CO", 6, 1, 100),
    (9, "Basement Glass Break", 19, 1, 100),
    (5257, "Key Fob - 1", 9, 1, None),
    (5514, "Keypad # 1 - 1", 10, 1, 100),
    (251, "Back Entry", 91, 1, None),
]

JSON_CT = "application/vnd.api+json; charset=utf-8"


def sensor_resource(
    dev: int, name: str, dtype: int, state: int, battery: int | None
) -> dict[str, Any]:
    return {
        "id": f"{UNIT}-{dev}",
        "type": "devices/sensor",
        "attributes": {
            "description": name,
            "deviceType": dtype,
            "state": state,
            "openClosedStatus": 2,
            "isBypassed": False,
            "isMalfunctioning": False,
            "batteryLevelNull": battery,
        },
    }


class FakeAdt:
    """Records what the client sent; flags change how it answers."""

    def __init__(self) -> None:
        self.trusted_ids: set[str] = set()
        self.next_device_id = 0
        self.login_posts = 0
        self.sessions: dict[
            str, dict[str, Any]
        ] = {}  # session id -> {afg, device, verified}
        self.partition_state = 3
        self.commands: list[tuple[str, dict[str, Any]]] = []
        self.codes_sent = 0
        self.expire_all = False
        self.sensor_overrides: dict[str, int] = {}
        self.command_status = 200
        # Reply to a command with this desiredState instead of applying it.
        self.command_ignored_desired: int | None = None
        # Answer every API call with this status and an HTML page (an outage).
        self.api_html_status: int | None = None
        # Wrong password lands on a 200 page on this host instead of the off-site redirect.
        self.refuse_onsite = False
        # Answer the login POST with this 5xx.
        self.login_status: int | None = None
        self.login_delay = 0.0
        self.partition_drop: list[str] = []
        self.api_paths: list[str] = []
        # An expired session answers 200 HTML instead of 403 (unrecorded shape).
        self.expired_as_html = False
        self.trust_status: int | None = None

    # ---- helpers
    def _session(self, request: web.Request) -> dict[str, Any] | None:
        sid = request.cookies.get("ASP.NET_SessionId")
        sess = self.sessions.get(sid or "")
        if sess is None or self.expire_all:
            return None
        if request.headers.get("ajaxrequestuniquekey") != sess["afg"]:
            return None
        return sess

    def _authorized(self, sess: dict[str, Any]) -> bool:
        return sess["device"] in self.trusted_ids or sess["verified"]

    def app(self) -> web.Application:
        app = web.Application()
        r = app.router
        r.add_post("/login.asp", self.login)
        r.add_get("/web/Default.aspx", self.default)
        r.add_get("/web/system/", self.landing)
        r.add_get("/web/system-install/", self.landing)
        r.add_route("*", "/web/api/{tail:.*}", self.api)
        return app

    # ---- login chain
    async def login(self, request: web.Request) -> web.Response:
        self.login_posts += 1
        if self.login_delay:
            await asyncio.sleep(self.login_delay)
        if self.login_status:
            return web.Response(
                status=self.login_status,
                text="<html>down</html>",
                content_type="text/html",
            )
        form = await request.post()
        if form.get("login") != USERNAME or form.get("password") != PASSWORD:
            if self.refuse_onsite:
                return web.Response(
                    text="<html>try again</html>", content_type="text/html"
                )
            raise web.HTTPFound("https://www.adt.com/control-login?m=login_fail")
        raise web.HTTPFound("/web/Default.aspx?sid=x")

    async def default(self, request: web.Request) -> web.Response:
        device = request.cookies.get("twoFactorAuthenticationId")
        if not device:
            self.next_device_id += 1
            device = f"device-{self.next_device_id:060d}"
        sid = f"s{len(self.sessions) + 1}"
        self.sessions[sid] = {"afg": f"afg-{sid}", "device": device, "verified": False}
        self.expire_all = False
        trusted = device in self.trusted_ids
        resp = web.HTTPFound("/web/system/" if trusted else "/web/system-install/")
        resp.set_cookie("ASP.NET_SessionId", sid)
        resp.set_cookie("afg", f"afg-{sid}")
        resp.set_cookie("twoFactorAuthenticationId", device)
        raise resp

    async def landing(self, request: web.Request) -> web.Response:
        return web.Response(text="<html>app</html>", content_type="text/html")

    # ---- API
    async def api(self, request: web.Request) -> web.Response:
        self.api_paths.append(request.path)
        if self.api_html_status:
            return web.Response(
                status=self.api_html_status,
                text="<html>oops</html>",
                content_type="text/html",
            )
        sess = self._session(request)
        if sess is None and self.expired_as_html:
            return web.Response(text="<html>login</html>", content_type="text/html")
        if sess is None:
            return web.json_response(
                {"errors": [{"status": "403", "detail": "NotAllowed", "code": 403}]},
                status=403,
                content_type="application/vnd.api+json",
            )
        path = request.match_info["tail"]
        tfa = f"engines/twoFactorAuthentication/twoFactorAuthentications/{IDENTITY_ID}"
        if path == "identities":
            return self._json(
                {
                    "data": [
                        {
                            "id": IDENTITY_ID,
                            "type": "identity",
                            "attributes": {},
                            "relationships": {
                                "selectedSystem": {
                                    "data": {"id": SYSTEM_ID, "type": "systems/system"}
                                }
                            },
                        }
                    ]
                }
            )
        if path == tfa:
            return self._json(
                {
                    "data": {
                        "id": IDENTITY_ID,
                        "attributes": {
                            "enabledTwoFactorTypes": 2,
                            "isCurrentDeviceTrusted": sess["device"]
                            in self.trusted_ids,
                        },
                    }
                }
            )
        if path == f"{tfa}/sendTwoFactorAuthenticationCodeViaSms":
            self.codes_sent += 1
            return self._json({"value": None})
        if path == f"{tfa}/verifyTwoFactorCode":
            body = await request.json()
            if body.get("code") != CODE or body.get("typeOf2FA") != 2:
                return self._json({"errors": [{"detail": "InvalidCode"}]}, status=422)
            sess["verified"] = True
            return self._json({"value": None})
        if path == f"{tfa}/trustTwoFactorDevice":
            if self.trust_status:
                return self._json(
                    {"errors": [{"detail": "Down"}]}, status=self.trust_status
                )
            if not sess["verified"]:
                return self._json({"errors": [{"detail": "NotVerified"}]}, status=422)
            self.trusted_ids.add(sess["device"])
            return self._json({"value": None})

        if not self._authorized(sess):
            return self._json({"errors": [{"detail": "TwoFactorRequired"}]}, status=409)

        if path == "systems/availableSystemItems":
            return self._json(
                {
                    "data": [
                        {
                            "id": SYSTEM_ID,
                            "type": "systems/availableSystemItem",
                            "attributes": {"name": "TEST OWNER's System"},
                        }
                    ]
                }
            )
        if path == f"systems/systems/{SYSTEM_ID}":
            return self._json(
                {
                    "data": {
                        "id": SYSTEM_ID,
                        "type": "systems/system",
                        "attributes": {
                            "description": "TEST OWNER's System",
                            "unitId": UNIT,
                        },
                        "relationships": {
                            "partitions": {
                                "data": [
                                    {"id": PARTITION_ID, "type": "devices/partition"}
                                ]
                            },
                            "sensors": {
                                "data": [
                                    {"id": f"{UNIT}-{s[0]}", "type": "devices/sensor"}
                                    for s in SENSORS
                                ]
                            },
                        },
                    }
                }
            )
        if path == f"devices/partitions/{PARTITION_ID}":
            return self._json({"data": self._partition()})
        if path.startswith(f"devices/partitions/{PARTITION_ID}/"):
            action = path.rsplit("/", 1)[1]
            self.commands.append((action, await request.json()))
            if self.command_ignored_desired is not None:
                data = self._partition()
                data["attributes"]["desiredState"] = self.command_ignored_desired
                return self._json({"data": data})
            if self.command_status != 200:
                return self._json(
                    {"errors": [{"detail": "Refused"}]}, status=self.command_status
                )
            self.partition_state = {"disarm": 1, "armStay": 2, "armAway": 3}[action]
            return self._json({"data": self._partition()})
        if path == "devices/sensors":
            ids = request.query.getall("ids[]", [])
            data = []
            for dev, name, dtype, state, battery in SENSORS:
                sid = f"{UNIT}-{dev}"
                if sid in ids:
                    data.append(
                        sensor_resource(
                            dev,
                            name,
                            dtype,
                            self.sensor_overrides.get(sid, state),
                            battery,
                        )
                    )
            return self._json({"data": data})
        if path == "websockets/token":
            return self._json(
                {"value": "tok", "metaData": {"endpoint": "ws://127.0.0.1:1/"}}
            )
        return self._json({"errors": [{"detail": "NotFound"}]}, status=404)

    def _partition(self) -> dict[str, Any]:
        data = {
            "id": PARTITION_ID,
            "type": "devices/partition",
            "attributes": {
                "description": "Panel",
                "state": self.partition_state,
                "desiredState": self.partition_state,
                "hasActiveAlarm": False,
                "isMalfunctioning": False,
                "canReceiveCommands": True,
            },
        }
        for key in self.partition_drop:
            del data["attributes"][key]
        return data

    @staticmethod
    def _json(body: dict[str, Any], status: int = 200) -> web.Response:
        return web.json_response(
            body, status=status, content_type="application/vnd.api+json"
        )
