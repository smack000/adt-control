"""Shared fixtures: a fake control.adt.com on 127.0.0.1 and clients pointed at it."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Generator
from unittest.mock import patch

import aiohttp
from aiohttp.test_utils import TestServer
from homeassistant.helpers.aiohttp_client import async_create_clientsession
import pytest

from custom_components.adt_control.api import AdtControlClient

from .fake_adt import FakeAdt


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Load custom_components in every test."""


@pytest.fixture
def fake() -> FakeAdt:
    """The fake cloud's state."""
    return FakeAdt()


@pytest.fixture
async def server(socket_enabled: None, fake: FakeAdt) -> AsyncGenerator[TestServer]:
    """The fake cloud, listening."""
    srv = TestServer(fake.app(), host="127.0.0.1")
    await srv.start_server()
    yield srv
    await srv.close()


@pytest.fixture
def base_url(server: TestServer) -> str:
    """Where the fake listens."""
    return str(server.make_url("")).rstrip("/")


def make_client(
    base_url: str, username: str, password: str, trust: str | None = None
) -> AdtControlClient:
    """A client on its own session; 127.0.0.1 cookies need an unsafe jar."""
    session = aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True))
    return AdtControlClient(session, username, password, trust, base_url=base_url)


@pytest.fixture
def patch_create_client(base_url: str) -> Generator[None]:
    """Point the integration's clients at the fake, and keep push off."""

    def _create(hass, username, password, trust_cookie=None, auto_cleanup=True):
        # An HA-managed session, as the real create_client makes, so HA closes it.
        session = async_create_clientsession(
            hass, auto_cleanup=auto_cleanup, cookie_jar=aiohttp.CookieJar(unsafe=True)
        )
        return AdtControlClient(
            session, username, password, trust_cookie, base_url=base_url
        )

    async def _no_push(self) -> None:
        return None

    with (
        patch("custom_components.adt_control.create_client", _create),
        patch("custom_components.adt_control.config_flow.create_client", _create),
        patch("custom_components.adt_control.websocket.PushListener.run", _no_push),
    ):
        yield
