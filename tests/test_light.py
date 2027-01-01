"""Tests for the Lifedomus lights."""

from http import HTTPStatus

from aiohttp import ClientPayloadError
import pytest
from pytest_homeassistant.common import MockConfigEntry, snapshot_platform
from syrupy.assertion import SnapshotAssertion

from homeassistant.components.light import (
    DOMAIN as LIGHT_DOMAIN,
    LightEntityStateAttribute,
    LightService,
    LightServiceArgument,
)
from homeassistant.const import ATTR_ENTITY_ID, STATE_OFF, STATE_ON, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from .conftest import BrokenBody, FakeGateway, GatewayResponse

ON_OFF_LIGHT = "light.laundry_laundry"
DIMMER = "light.kitchen_kitchen"
LED_STRIP = "light.living_room_led_strip"
ON_OFF_KEY = "DEVC_00000000000000000000000000000000401"
DIMMER_KEY = "DEVC_00000000000000000000000000000000403"
LED_STRIP_KEY = "DEVC_00000000000000000000000000000000405"


@pytest.fixture
def platforms() -> list[Platform]:
    """Set up the light platform only."""
    return [Platform.LIGHT]


@pytest.mark.usefixtures("init_integration")
async def test_entities(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    snapshot: SnapshotAssertion,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test the light entities and their states."""
    await snapshot_platform(hass, entity_registry, snapshot, mock_config_entry.entry_id)


@pytest.mark.usefixtures("init_integration")
async def test_on_off_light(hass: HomeAssistant, gateway: FakeGateway) -> None:
    """Test switching an on/off light through its switch property."""
    await hass.services.async_call(
        LIGHT_DOMAIN,
        LightService.TURN_ON,
        {ATTR_ENTITY_ID: ON_OFF_LIGHT},
        blocking=True,
    )
    assert hass.states.get(ON_OFF_LIGHT).state == STATE_ON

    await hass.services.async_call(
        LIGHT_DOMAIN,
        LightService.TURN_OFF,
        {ATTR_ENTITY_ID: ON_OFF_LIGHT},
        blocking=True,
    )

    assert hass.states.get(ON_OFF_LIGHT).state == STATE_OFF
    assert gateway.actions() == [
        (ON_OFF_KEY, "CLSID-DEVC-PROP-TOR-SW", "CLSID-ACTION-ON", None),
        (ON_OFF_KEY, "CLSID-DEVC-PROP-TOR-SW", "CLSID-ACTION-OFF", None),
    ]


@pytest.mark.usefixtures("init_integration")
async def test_dimmer(hass: HomeAssistant, gateway: FakeGateway) -> None:
    """Test the brightness and the switch of a dimmer."""
    await hass.services.async_call(
        LIGHT_DOMAIN,
        LightService.TURN_ON,
        {ATTR_ENTITY_ID: DIMMER, LightServiceArgument.BRIGHTNESS: 64},
        blocking=True,
    )
    assert (
        hass.states.get(DIMMER).attributes[LightEntityStateAttribute.BRIGHTNESS] == 64
    )

    await hass.services.async_call(
        LIGHT_DOMAIN, LightService.TURN_ON, {ATTR_ENTITY_ID: DIMMER}, blocking=True
    )
    await hass.services.async_call(
        LIGHT_DOMAIN, LightService.TURN_OFF, {ATTR_ENTITY_ID: DIMMER}, blocking=True
    )

    assert hass.states.get(DIMMER).state == STATE_OFF
    assert gateway.actions() == [
        (
            DIMMER_KEY,
            "CLSID-DEVC-PROP-DIMMER-VA-POS",
            "CLSID-ACTION-VALUE",
            "<args><arg><name>percentage</name><value>25</value></arg></args>",
        ),
        (DIMMER_KEY, "CLSID-DEVC-PROP-DIMMER-SW", "CLSID-ACTION-ON", None),
        (DIMMER_KEY, "CLSID-DEVC-PROP-DIMMER-SW", "CLSID-ACTION-OFF", None),
    ]


def _channel_actions(red: int, green: int, blue: int, cold: int, warm: int) -> list:
    """Return the VALUE actions writing the five channels of the LED strip."""
    return [
        (
            LED_STRIP_KEY,
            f"CLSID-DEVC-PROP-LEDRGB-VA-{channel}",
            "CLSID-ACTION-VALUE",
            f"<args><arg><name>color</name><value>{level}</value></arg></args>",
        )
        for channel, level in zip(
            ("R", "G", "B", "CW", "WW"), (red, green, blue, cold, warm), strict=True
        )
    ]


@pytest.mark.usefixtures("init_integration")
async def test_led_strip(hass: HomeAssistant, gateway: FakeGateway) -> None:
    """Test the color, the brightness and the switch of an RGBWW LED strip."""
    await hass.services.async_call(
        LIGHT_DOMAIN,
        LightService.TURN_ON,
        {
            ATTR_ENTITY_ID: LED_STRIP,
            LightServiceArgument.RGBWW_COLOR: (255, 0, 0, 0, 0),
        },
        blocking=True,
    )
    await hass.services.async_call(
        LIGHT_DOMAIN, LightService.TURN_OFF, {ATTR_ENTITY_ID: LED_STRIP}, blocking=True
    )
    await hass.services.async_call(
        LIGHT_DOMAIN,
        LightService.TURN_ON,
        {ATTR_ENTITY_ID: LED_STRIP, LightServiceArgument.BRIGHTNESS: 102},
        blocking=True,
    )
    await hass.services.async_call(
        LIGHT_DOMAIN, LightService.TURN_ON, {ATTR_ENTITY_ID: LED_STRIP}, blocking=True
    )

    state = hass.states.get(LED_STRIP)
    assert state.state == STATE_ON
    assert state.attributes[LightEntityStateAttribute.BRIGHTNESS] == 102
    assert state.attributes[LightEntityStateAttribute.RGBWW_COLOR] == (255, 0, 0, 0, 0)
    # The current brightness scales the requested color, and the warm-white
    # channel is never written at zero.
    assert gateway.actions() == [
        *_channel_actions(200, 0, 0, 0, 1),
        (LED_STRIP_KEY, "CLSID-DEVC-PROP-LEDRGB-SW", "CLSID-ACTION-OFF", None),
        (LED_STRIP_KEY, "CLSID-DEVC-PROP-LEDRGB-SW", "CLSID-ACTION-ON", None),
        *_channel_actions(102, 0, 0, 0, 1),
        (LED_STRIP_KEY, "CLSID-DEVC-PROP-LEDRGB-SW", "CLSID-ACTION-ON", None),
    ]


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(HTTPStatus.SERVICE_UNAVAILABLE, id="http error"),
        pytest.param(BrokenBody(TimeoutError()), id="stalled body"),
        pytest.param(BrokenBody(ClientPayloadError()), id="interrupted body"),
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_action_failure(
    hass: HomeAssistant, gateway: FakeGateway, response: GatewayResponse
) -> None:
    """Test that a failed action raises and restores the reported state."""
    gateway.set("CoreServices/ExecuteOneAction", response)

    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            LIGHT_DOMAIN,
            LightService.TURN_ON,
            {ATTR_ENTITY_ID: ON_OFF_LIGHT},
            blocking=True,
        )

    assert err.value.translation_key == "action_failed"
    assert err.value.translation_placeholders["action"] == "CLSID-ACTION-ON"
    assert hass.states.get(ON_OFF_LIGHT).state == STATE_OFF
