"""Tests for the Lifedomus device coordinators."""

from datetime import timedelta
from http import HTTPStatus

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

from .conftest import FakeGateway, FakeTLS

LIGHTS = f"Mobile/GetDevicesFromCatg/{LdDeviceCategory.ACTUATOR_LIGHT}"
LIGHT = "light.laundry_laundry"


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
    """Test that another certificate presented while running raises a repair issue."""
    tls.certificate = b"other certificate"

    await _async_poll(hass, freezer)

    assert hass.states.get(LIGHT).state == STATE_UNAVAILABLE
    assert issue_registry.async_get_issue(
        DOMAIN, f"identity_changed_{init_integration.entry_id}"
    )


@pytest.mark.usefixtures("init_integration")
async def test_session_renewed(
    hass: HomeAssistant, gateway: FakeGateway, freezer: FrozenDateTimeFactory
) -> None:
    """Test that an expired session is renewed and the request retried."""
    gateway.set(
        LIGHTS,
        [HTTPStatus.FORBIDDEN, await async_load_fixture(hass, "devices_light.xml")],
    )

    await _async_poll(hass, freezer)

    assert hass.states.get(LIGHT).state == STATE_OFF
    assert len(gateway.requests("User/Login")) == 2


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
