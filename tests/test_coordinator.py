"""Tests for the Lifedomus device coordinators."""

import asyncio
from datetime import timedelta
from http import HTTPStatus

from aiohttp import ClientPayloadError
from custom_components.lifedomus.const import (
    DOMAIN,
    LD_POLL_INTERVAL_S,
    LdDeviceCategory,
)
from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_load_fixture,
)

from homeassistant.config_entries import SOURCE_REAUTH
from homeassistant.const import STATE_OFF, STATE_UNAVAILABLE, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .conftest import (
    CERTIFICATE,
    NEW_CERTIFICATE,
    BrokenBody,
    FakeGateway,
    FakeTLS,
    GatewayResponse,
)

LISTING = "Mobile/GetDevicesFromCatg"
LIGHTS = f"{LISTING}/{LdDeviceCategory.ACTUATOR_LIGHT}"
COVERS = f"{LISTING}/{LdDeviceCategory.ACTUATOR_MOTOR}"
LIGHT = "light.laundry_laundry"
LIGHT_KEY = "DEVC_00000000000000000000000000000000401"
OTHER_SESSION_KEY = "0th3rs3ss10nk3y00000000000000000000000ab"


@pytest.fixture
def platforms() -> list[Platform]:
    """Set up the light platform only."""
    return [Platform.LIGHT]


async def _async_poll(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """Advance the time to the next poll of the coordinators."""
    freezer.tick(timedelta(seconds=LD_POLL_INTERVAL_S))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


@pytest.mark.usefixtures("init_integration")
async def test_new_device(
    hass: HomeAssistant, gateway: FakeGateway, freezer: FrozenDateTimeFactory
) -> None:
    """Test that a device reported by a later poll gets its entities."""
    new_light = (
        (await async_load_fixture(hass, "devices_light.xml"))
        .split("<device>")[1]
        .split("</device>")[0]
    )
    gateway.set(
        LIGHTS,
        (await async_load_fixture(hass, "devices_light.xml")).replace(
            "</return>",
            "<device>"
            + new_light.replace("0401", "0499").replace("Laundry", "Cellar")
            + "</device></return>",
        ),
    )

    await _async_poll(hass, freezer)

    assert hass.states.get("light.cellar_cellar").state == STATE_OFF


@pytest.mark.usefixtures("init_integration")
async def test_update_failed(
    hass: HomeAssistant, gateway: FakeGateway, freezer: FrozenDateTimeFactory
) -> None:
    """Test that the entities are unavailable while the gateway cannot be polled."""
    gateway.set(LIGHTS, HTTPStatus.SERVICE_UNAVAILABLE)
    await _async_poll(hass, freezer)
    assert hass.states.get(LIGHT).state == STATE_UNAVAILABLE

    gateway.set(LIGHTS, await async_load_fixture(hass, "devices_light.xml"))
    await _async_poll(hass, freezer)
    assert hass.states.get(LIGHT).state == STATE_OFF


async def test_identity_changed(
    hass: HomeAssistant,
    tls: FakeTLS,
    freezer: FrozenDateTimeFactory,
    init_integration: MockConfigEntry,
    issue_registry: ir.IssueRegistry,
) -> None:
    """Test the repair issue of a certificate changed while running, until it is back."""
    issue_id = f"identity_changed_{init_integration.entry_id}"
    tls.certificate = NEW_CERTIFICATE

    await _async_poll(hass, freezer)

    assert hass.states.get(LIGHT).state == STATE_UNAVAILABLE
    assert issue_registry.async_get_issue(DOMAIN, issue_id)

    tls.certificate = CERTIFICATE
    await _async_poll(hass, freezer)

    assert hass.states.get(LIGHT).state == STATE_OFF
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None


@pytest.mark.parametrize(
    "refusal",
    [
        pytest.param(HTTPStatus.FORBIDDEN, id="refused"),
        pytest.param(
            BrokenBody(ClientPayloadError(), HTTPStatus.FORBIDDEN), id="unreadable body"
        ),
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_session_renewed(
    hass: HomeAssistant,
    gateway: FakeGateway,
    freezer: FrozenDateTimeFactory,
    refusal: GatewayResponse,
) -> None:
    """Test that an expired session is renewed and the request retried."""
    gateway.set(LIGHTS, [refusal, await async_load_fixture(hass, "devices_light.xml")])

    await _async_poll(hass, freezer)

    assert hass.states.get(LIGHT).state == STATE_OFF
    assert len(gateway.requests("User/Login")) == 2


@pytest.mark.parametrize(
    ("login", "retries", "state"),
    [
        pytest.param(
            f"<return>{OTHER_SESSION_KEY}</return>", 1, STATE_OFF, id="renewed"
        ),
        pytest.param(
            HTTPStatus.SERVICE_UNAVAILABLE, 0, STATE_UNAVAILABLE, id="not renewed"
        ),
    ],
)
async def test_session_renewed_once(
    hass: HomeAssistant,
    gateway: FakeGateway,
    init_integration: MockConfigEntry,
    login: GatewayResponse,
    retries: int,
    state: str,
) -> None:
    """Test that the requests refused together share one renewal and its outcome."""
    coordinators = init_integration.runtime_data.coordinators
    gateway.set(
        LIGHTS,
        [HTTPStatus.FORBIDDEN, await async_load_fixture(hass, "devices_light.xml")],
    )
    gateway.set(
        COVERS,
        [HTTPStatus.FORBIDDEN, await async_load_fixture(hass, "devices_cover.xml")],
    )
    gateway.set("User/Login", login)
    gateway.gates["User/Login"] = asyncio.Event()

    for coordinator in coordinators:
        hass.async_create_task(coordinator.async_refresh())
    assert len(gateway.requests(LISTING)) == 2 * len(coordinators)
    gateway.gates["User/Login"].set()
    await hass.async_block_till_done()

    assert len(gateway.requests("User/Login")) == 2
    assert len(gateway.requests(LISTING)) == 2 * (len(coordinators) + retries)
    assert hass.states.get(LIGHT).state == state


async def test_session_renewed_meanwhile(
    hass: HomeAssistant, gateway: FakeGateway, init_integration: MockConfigEntry
) -> None:
    """Test that a request refused after the renewal is only sent again."""
    runtime = init_integration.runtime_data
    gateway.set(
        LIGHTS,
        [HTTPStatus.FORBIDDEN, await async_load_fixture(hass, "devices_light.xml")],
    )
    gateway.set(
        COVERS,
        [HTTPStatus.FORBIDDEN, await async_load_fixture(hass, "devices_cover.xml")],
    )
    gate = gateway.gates[LISTING] = asyncio.Event()
    refresh = hass.async_create_task(runtime.cover.async_refresh())
    del gateway.gates[LISTING]

    await runtime.light.async_refresh()
    assert len(gateway.requests("User/Login")) == 2
    gate.set()
    await refresh

    assert runtime.cover.last_update_success
    assert len(gateway.requests("User/Login")) == 2


async def test_session_renewal_cancelled(
    hass: HomeAssistant, gateway: FakeGateway, init_integration: MockConfigEntry
) -> None:
    """Test that a waiting request renews the session when the first one is cancelled."""
    runtime = init_integration.runtime_data
    gateway.set("CoreServices/ExecuteOneAction", HTTPStatus.FORBIDDEN)
    gateway.set(
        LIGHTS,
        [HTTPStatus.FORBIDDEN, await async_load_fixture(hass, "devices_light.xml")],
    )
    gateway.gates["User/Login"] = asyncio.Event()
    action = hass.async_create_task(
        runtime.api.async_execute_one_action(
            target_key=LIGHT_KEY, prop_clsid="", action_clsid=""
        )
    )
    refresh = hass.async_create_task(runtime.light.async_refresh())

    action.cancel()
    gateway.gates["User/Login"].set()
    await refresh

    assert action.cancelled()
    assert runtime.light.last_update_success
    assert len(gateway.requests("User/Login")) == 3


@pytest.mark.usefixtures("init_integration")
async def test_session_refused(
    hass: HomeAssistant, gateway: FakeGateway, freezer: FrozenDateTimeFactory
) -> None:
    """Test that a password rejected while polling starts a reauthentication."""
    gateway.set(LIGHTS, HTTPStatus.FORBIDDEN)
    gateway.set("User/Login", "")

    await _async_poll(hass, freezer)

    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == [SOURCE_REAUTH]
