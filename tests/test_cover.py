"""Tests for the Lifedomus covers."""

from http import HTTPStatus

from custom_components.lifedomus.const import LdDeviceCategory
import pytest
from pytest_homeassistant.common import MockConfigEntry, snapshot_platform
from syrupy.assertion import SnapshotAssertion

from homeassistant.components.cover import (
    DOMAIN as COVER_DOMAIN,
    CoverEntityStateAttribute,
    CoverService,
    CoverServiceArgument,
    CoverState,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_ENTITY_ID, STATE_UNKNOWN, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from .conftest import FakeGateway

COVER = "cover.kitchen_kitchen"
COVER_KEY = "DEVC_00000000000000000000000000000000301"
COVERS = f"Mobile/GetDevicesFromCatg/{LdDeviceCategory.ACTUATOR_MOTOR}"
POSITION_DEVICE = (
    "<return><device><device_key>DEVC_00000000000000000000000000000000399</device_key>"
    "<device_clsid>CLSID-DEVC-A-MO09</device_clsid><room_label>Hall</room_label>"
    "<label>Hall</label><states><state>"
    "<state_clsid>CLSID-STATE-POSITION-PERCENTAGE</state_clsid>"
    "<values><value><value>{}</value></value></values>"
    "</state></states></device></return>"
)


@pytest.fixture
def platforms() -> list[Platform]:
    """Set up the cover platform only."""
    return [Platform.COVER]


@pytest.mark.usefixtures("init_integration")
async def test_entities(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    snapshot: SnapshotAssertion,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test the cover entities and their states."""
    await snapshot_platform(hass, entity_registry, snapshot, mock_config_entry.entry_id)


@pytest.mark.parametrize(
    "gateway_overrides",
    [
        pytest.param({COVERS: POSITION_DEVICE.format(value)}, id=value)
        for value in ("NaN", "Infinity")
    ],
)
async def test_position_not_finite(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """Test that a position that is not a finite number is unknown, without any failure."""
    assert init_integration.state is ConfigEntryState.LOADED
    assert hass.states.get("cover.hall_hall").state == STATE_UNKNOWN


@pytest.mark.usefixtures("init_integration")
async def test_cover_actions(hass: HomeAssistant, gateway: FakeGateway) -> None:
    """Test the motor actions, with the position scale inverted for the gateway."""
    await hass.services.async_call(
        COVER_DOMAIN,
        CoverService.SET_POSITION,
        {ATTR_ENTITY_ID: COVER, CoverServiceArgument.POSITION: 25},
        blocking=True,
    )
    assert (
        hass.states.get(COVER).attributes[CoverEntityStateAttribute.CURRENT_POSITION]
        == 25
    )

    await hass.services.async_call(
        COVER_DOMAIN, CoverService.CLOSE, {ATTR_ENTITY_ID: COVER}, blocking=True
    )
    assert hass.states.get(COVER).state == CoverState.CLOSED

    await hass.services.async_call(
        COVER_DOMAIN, CoverService.OPEN, {ATTR_ENTITY_ID: COVER}, blocking=True
    )
    await hass.services.async_call(
        COVER_DOMAIN, CoverService.STOP, {ATTR_ENTITY_ID: COVER}, blocking=True
    )

    assert hass.states.get(COVER).state == CoverState.OPEN
    assert gateway.actions() == [
        (
            COVER_KEY,
            "CLSID-DEVC-PROP-MOTOR-VA-POS",
            "CLSID-ACTION-VALUE",
            "<args><arg><name>position</name><value>75</value></arg></args>",
        ),
        (COVER_KEY, "CLSID-DEVC-PROP-MOTOR-UD", "CLSID-ACTION-DOWN", None),
        (COVER_KEY, "CLSID-DEVC-PROP-MOTOR-UD", "CLSID-ACTION-UP", None),
        (COVER_KEY, "CLSID-DEVC-PROP-MOTOR-SW-STOP", "CLSID-ACTION-STOP", None),
    ]


@pytest.mark.usefixtures("init_integration")
async def test_action_failure(hass: HomeAssistant, gateway: FakeGateway) -> None:
    """Test that a refused action restores the reported position."""
    reported = hass.states.get(COVER)
    gateway.set("CoreServices/ExecuteOneAction", HTTPStatus.SERVICE_UNAVAILABLE)

    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            COVER_DOMAIN, CoverService.CLOSE, {ATTR_ENTITY_ID: COVER}, blocking=True
        )

    state = hass.states.get(COVER)
    assert (state.state, state.attributes) == (reported.state, reported.attributes)
