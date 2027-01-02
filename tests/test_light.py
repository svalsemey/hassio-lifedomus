"""Tests for the Lifedomus lights."""

from http import HTTPStatus
import logging
from typing import Any

from aiohttp import ClientPayloadError
from custom_components.lifedomus.const import DOMAIN, LdDeviceCategory
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_capture_events,
    snapshot_platform,
)
from syrupy.assertion import SnapshotAssertion

from homeassistant.components.light import (
    DOMAIN as LIGHT_DOMAIN,
    LightEntityStateAttribute,
    LightService,
    LightServiceArgument,
)
from homeassistant.const import (
    ATTR_ENTITY_ID,
    EVENT_STATE_CHANGED,
    STATE_OFF,
    STATE_ON,
    STATE_UNKNOWN,
    Platform,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er, issue_registry as ir

from .conftest import (
    HOST,
    NEW_CERTIFICATE,
    BrokenBody,
    FakeGateway,
    FakeTLS,
    GatewayResponse,
)

ON_OFF_LIGHT = "light.laundry_laundry"
DIMMER = "light.kitchen_kitchen"
LED_STRIP = "light.living_room_led_strip"
ON_OFF_KEY = "DEVC_00000000000000000000000000000000401"
DIMMER_KEY = "DEVC_00000000000000000000000000000000403"
LED_STRIP_KEY = "DEVC_00000000000000000000000000000000405"

LIGHTS_REQUEST = f"Mobile/GetDevicesFromCatg/{LdDeviceCategory.ACTUATOR_LIGHT}"
STATE_REQUEST = "Mobile/GetDeviceState"
ACTION_REQUEST = "CoreServices/ExecuteOneAction"
SWITCH_ON_STRIP = (
    LED_STRIP_KEY,
    "CLSID-DEVC-PROP-LEDRGB-SW",
    "CLSID-ACTION-ON",
    None,
)
CHANNEL_STATES = (
    "CLSID-STATE-VALUE-LED-RED",
    "CLSID-STATE-VALUE-LED-GREEN",
    "CLSID-STATE-VALUE-LED-BLUE",
    "CLSID-STATE-VALUE-LED-COLD-WHITE",
    "CLSID-STATE-VALUE-LED-WARM-WHITE",
)


@pytest.fixture
def platforms() -> list[Platform]:
    """Set up the light platform only."""
    return [Platform.LIGHT]


def _device_state(device_key: str, prop_clsid: str, states: dict[str, str]) -> str:
    """Return the state response of a device with one action and these values."""
    values = "".join(
        f"<state><state_clsid>{state}</state_clsid>"
        f"<values><value><value>{value}</value></value></values></state>"
        for state, value in states.items()
    )
    return (
        f"<return><device_key>{device_key}</device_key><states>{values}</states>"
        f"<actions><action><prop_clsid>{prop_clsid}</prop_clsid></action></actions>"
        "</return>"
    )


def _strip_state(is_on: bool, *levels: int) -> str:
    """Return the state response of the LED strip."""
    return _device_state(
        LED_STRIP_KEY,
        "CLSID-DEVC-PROP-LEDRGB-SW",
        {"CLSID-STATE-LED": str(is_on).lower()}
        | dict(zip(CHANNEL_STATES, map(str, levels), strict=True)),
    )


async def _async_turn_on(hass: HomeAssistant, entity_id: str, **data: Any) -> None:
    """Turn a light on with these service arguments."""
    await hass.services.async_call(
        LIGHT_DOMAIN,
        LightService.TURN_ON,
        {ATTR_ENTITY_ID: entity_id, **data},
        blocking=True,
    )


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


@pytest.mark.usefixtures("init_integration")
async def test_dimmer_lowest_brightness(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """Test that the lowest brightness does not switch a dimmer off."""
    await _async_turn_on(hass, DIMMER, brightness=1)

    assert hass.states.get(DIMMER).state == STATE_ON
    assert gateway.actions() == [
        (
            DIMMER_KEY,
            "CLSID-DEVC-PROP-DIMMER-VA-POS",
            "CLSID-ACTION-VALUE",
            "<args><arg><name>percentage</name><value>1</value></arg></args>",
        )
    ]


async def test_dimmer_switched_on_again(
    hass: HomeAssistant, gateway: FakeGateway, init_integration: MockConfigEntry
) -> None:
    """Test that a dimmer switched on again keeps its last known brightness."""
    await hass.services.async_call(
        LIGHT_DOMAIN, LightService.TURN_OFF, {ATTR_ENTITY_ID: DIMMER}, blocking=True
    )
    gateway.set(
        STATE_REQUEST,
        _device_state(
            DIMMER_KEY,
            "CLSID-DEVC-PROP-DIMMER-VA-POS",
            {"CLSID-STATE-LIGHT": "false", "CLSID-STATE-POSITION-PERCENTAGE": "0"},
        ),
    )
    await init_integration.runtime_data.light.async_refresh_device(DIMMER_KEY)
    assert hass.states.get(DIMMER).state == STATE_OFF

    await _async_turn_on(hass, DIMMER)

    state = hass.states.get(DIMMER)
    assert state.state == STATE_ON
    assert state.attributes[LightEntityStateAttribute.BRIGHTNESS] == 153


@pytest.mark.parametrize(
    ("entity_id", "device_key", "prop_clsid", "states", "expected"),
    [
        pytest.param(
            "light.terrace_terrace",
            "DEVC_00000000000000000000000000000000406",
            "CLSID-DEVC-PROP-TOR-SW",
            {"CLSID-STATE-OPENED": "false"},
            (STATE_OFF, None, None),
            id="generic toggle device off",
        ),
        pytest.param(
            ON_OFF_LIGHT,
            ON_OFF_KEY,
            "CLSID-DEVC-PROP-TOR-SW",
            {"CLSID-STATE-LIGHT": ""},
            (STATE_UNKNOWN, None, None),
            id="light without value",
        ),
        pytest.param(
            DIMMER,
            DIMMER_KEY,
            "CLSID-DEVC-PROP-DIMMER-VA-POS",
            {"CLSID-STATE-POSITION-PERCENTAGE": "30"},
            (STATE_ON, 76, None),
            id="dimmer reporting its level only",
        ),
        pytest.param(
            DIMMER,
            DIMMER_KEY,
            "CLSID-DEVC-PROP-DIMMER-VA-POS",
            {"CLSID-STATE-LIGHT": "true", "CLSID-STATE-POSITION-PERCENTAGE": "?"},
            (STATE_ON, 153, None),
            id="dimmer with an unreadable level",
        ),
        pytest.param(
            LED_STRIP,
            LED_STRIP_KEY,
            "CLSID-DEVC-PROP-LEDRGB-SW",
            {"CLSID-STATE-LED": "true"},
            (STATE_ON, 200, (255, 128, 0, 0, 64)),
            id="strip without channels",
        ),
        pytest.param(
            LED_STRIP,
            LED_STRIP_KEY,
            "CLSID-DEVC-PROP-LEDRGB-SW",
            {
                "CLSID-STATE-LED": "true",
                "CLSID-STATE-VALUE-LED-RED": "90",
                "CLSID-STATE-VALUE-LED-BLUE": "",
            },
            (STATE_ON, 200, (255, 128, 0, 0, 64)),
            id="strip with a channel without level",
        ),
        pytest.param(
            LED_STRIP,
            LED_STRIP_KEY,
            "CLSID-DEVC-PROP-LEDRGB-SW",
            {"CLSID-STATE-LED": "true", "CLSID-STATE-VALUE-LED-RED": "90"},
            (STATE_ON, 90, (255, 0, 0, 0, 0)),
            id="strip with a single channel",
        ),
    ],
)
async def test_reported_state(
    hass: HomeAssistant,
    gateway: FakeGateway,
    init_integration: MockConfigEntry,
    entity_id: str,
    device_key: str,
    prop_clsid: str,
    states: dict[str, str],
    expected: tuple[str, int | None, tuple[int, ...] | None],
) -> None:
    """Test the state of a light according to the values the gateway reports."""
    gateway.set(STATE_REQUEST, _device_state(device_key, prop_clsid, states))

    await init_integration.runtime_data.light.async_refresh_device(device_key)

    state = hass.states.get(entity_id)
    assert (
        state.state,
        state.attributes.get(LightEntityStateAttribute.BRIGHTNESS),
        state.attributes.get(LightEntityStateAttribute.RGBWW_COLOR),
    ) == expected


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
        SWITCH_ON_STRIP,
        *_channel_actions(102, 0, 0, 0, 1),
        SWITCH_ON_STRIP,
    ]


async def test_led_strip_notified_while_written(
    hass: HomeAssistant, gateway: FakeGateway, init_integration: MockConfigEntry
) -> None:
    """Test that a strip notifying each channel written keeps the requested color."""
    lights = init_integration.runtime_data.light
    before, after = (200, 100, 0, 0, 50), (0, 0, 200, 0, 8)
    gate = gateway.hold(ACTION_REQUEST)
    turn_on = hass.async_create_task(
        _async_turn_on(hass, LED_STRIP, rgbww_color=(0, 0, 255, 0, 10))
    )
    for written in range(len(after)):
        await gate.reached.wait()
        gateway.set(
            STATE_REQUEST, _strip_state(True, *after[:written], *before[written:])
        )
        assert not await lights.async_refresh_device(LED_STRIP_KEY)
        held, gate = gate, gateway.hold(ACTION_REQUEST)
        held.set()
    gate.set()
    gateway.set(STATE_REQUEST, _strip_state(True, *after))
    await turn_on
    assert await lights.async_refresh_device(LED_STRIP_KEY)

    state = hass.states.get(LED_STRIP)
    assert state.attributes[LightEntityStateAttribute.BRIGHTNESS] == 200
    assert state.attributes[LightEntityStateAttribute.RGBWW_COLOR] == (0, 0, 255, 0, 10)

    await _async_turn_on(hass, LED_STRIP, brightness=128)

    assert gateway.actions() == [
        *_channel_actions(*after),
        *_channel_actions(0, 0, 128, 0, 5),
    ]


@pytest.mark.parametrize(
    "reported",
    [
        pytest.param([(False, 200, 100, 0, 0, 0)], id="warm white cleared"),
        pytest.param([(False, 0, 0, 0, 0, 0)], id="all channels cleared"),
        pytest.param(
            [(True, 0, 0, 0, 0, 0), (False, 0, 0, 0, 0, 0)],
            id="all channels cleared first",
        ),
        pytest.param(
            [(True, 200, 100, 0, 0, 0), (False, 200, 100, 0, 0, 0)],
            id="warm white cleared first",
        ),
    ],
)
async def test_led_strip_switched_off(
    hass: HomeAssistant,
    gateway: FakeGateway,
    init_integration: MockConfigEntry,
    reported: list[tuple[bool, int, int, int, int, int]],
) -> None:
    """Test that a strip keeps its color while the gateway clears its channels."""
    gateway.set(STATE_REQUEST, [_strip_state(*state) for state in reported])
    for _ in reported:
        await init_integration.runtime_data.light.async_refresh_device(LED_STRIP_KEY)
    assert hass.states.get(LED_STRIP).state == STATE_OFF

    await _async_turn_on(hass, LED_STRIP, brightness=100)

    state = hass.states.get(LED_STRIP)
    assert state.attributes[LightEntityStateAttribute.RGBWW_COLOR] == (
        255,
        128,
        0,
        0,
        64,
    )
    assert gateway.actions() == [SWITCH_ON_STRIP, *_channel_actions(100, 50, 0, 0, 25)]


async def test_led_strip_changed_while_off(
    hass: HomeAssistant, gateway: FakeGateway, init_integration: MockConfigEntry
) -> None:
    """Test that the color given to a strip by another application is lit."""
    gateway.set(STATE_REQUEST, _strip_state(False, 0, 0, 200, 0, 0))
    await init_integration.runtime_data.light.async_refresh_device(LED_STRIP_KEY)

    await _async_turn_on(hass, LED_STRIP, brightness=100)

    assert gateway.actions() == [SWITCH_ON_STRIP, *_channel_actions(0, 0, 100, 0, 1)]


@pytest.mark.parametrize(
    ("gateway_overrides", "levels"),
    [
        pytest.param(
            {LIGHTS_REQUEST: _strip_state(False, 0, 0, 0, 0, 0)},
            (128, 128, 128, 128, 128),
            id="all channels cleared",
        ),
        pytest.param(
            {LIGHTS_REQUEST: _strip_state(False, 200, 100, 0, 0, 0)},
            (128, 64, 0, 0, 1),
            id="warm white cleared",
        ),
        pytest.param(
            {
                LIGHTS_REQUEST: _device_state(
                    LED_STRIP_KEY,
                    "CLSID-DEVC-PROP-LEDRGB-SW",
                    {"CLSID-STATE-LED": "false", "CLSID-STATE-VALUE-LED-RED": ""},
                )
            },
            (128, 128, 128, 128, 128),
            id="channel without level",
        ),
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_led_strip_off_at_start(
    hass: HomeAssistant, gateway: FakeGateway, levels: tuple[int, int, int, int, int]
) -> None:
    """Test the color of a strip that Home Assistant has never seen on."""
    [strip] = hass.states.async_entity_ids(LIGHT_DOMAIN)

    await _async_turn_on(hass, strip, brightness=128)

    assert gateway.actions() == [SWITCH_ON_STRIP, *_channel_actions(*levels)]


async def test_led_strip_switched_on(
    hass: HomeAssistant, gateway: FakeGateway, init_integration: MockConfigEntry
) -> None:
    """Test the warm white the gateway sets by itself when it switches a strip on."""
    lights = init_integration.runtime_data.light
    gateway.set(
        STATE_REQUEST,
        [
            _strip_state(False, 200, 100, 0, 0, 0),
            _strip_state(True, 200, 100, 0, 0, 0),
            _strip_state(True, 200, 100, 0, 0, 255),
        ],
    )
    await lights.async_refresh_device(LED_STRIP_KEY)
    await lights.async_refresh_device(LED_STRIP_KEY)
    state = hass.states.get(LED_STRIP)
    assert state.attributes[LightEntityStateAttribute.BRIGHTNESS] == 200
    assert state.attributes[LightEntityStateAttribute.RGBWW_COLOR] == (
        255,
        128,
        0,
        0,
        64,
    )

    await lights.async_refresh_device(LED_STRIP_KEY)

    state = hass.states.get(LED_STRIP)
    assert state.attributes[LightEntityStateAttribute.BRIGHTNESS] == 255
    assert state.attributes[LightEntityStateAttribute.RGBWW_COLOR] == (
        200,
        100,
        0,
        0,
        255,
    )


@pytest.mark.parametrize(
    ("color", "dimmed"),
    [
        pytest.param((255, 0, 0, 0, 0), (3, 0, 0, 0, 1), id="saturated color"),
        pytest.param((255, 90, 0, 0, 40), (3, 1, 0, 0, 1), id="rounded channels"),
    ],
)
async def test_led_strip_dimmed(
    hass: HomeAssistant,
    gateway: FakeGateway,
    init_integration: MockConfigEntry,
    color: tuple[int, int, int, int, int],
    dimmed: tuple[int, int, int, int, int],
) -> None:
    """Test that a strip dimmed to a few levels keeps its color."""
    await _async_turn_on(hass, LED_STRIP, rgbww_color=color, brightness=3)
    gateway.set(STATE_REQUEST, _strip_state(True, *dimmed))
    await init_integration.runtime_data.light.async_refresh_device(LED_STRIP_KEY)

    await _async_turn_on(hass, LED_STRIP, brightness=255)

    assert gateway.actions() == [
        *_channel_actions(*dimmed),
        *_channel_actions(*color[:-1], max(1, color[-1])),
    ]


async def test_led_strip_warm_white_floor(
    hass: HomeAssistant, gateway: FakeGateway, init_integration: MockConfigEntry
) -> None:
    """Test that the lowest warm-white level is not part of a reported color."""
    lights = init_integration.runtime_data.light
    gateway.set(
        STATE_REQUEST,
        [_strip_state(True, 5, 0, 0, 0, 1), _strip_state(True, 0, 0, 0, 0, 1)],
    )
    await lights.async_refresh_device(LED_STRIP_KEY)
    state = hass.states.get(LED_STRIP)
    assert state.attributes[LightEntityStateAttribute.RGBWW_COLOR] == (255, 0, 0, 0, 0)

    await lights.async_refresh_device(LED_STRIP_KEY)

    state = hass.states.get(LED_STRIP)
    assert state.attributes[LightEntityStateAttribute.RGBWW_COLOR] == (0, 0, 0, 0, 255)


@pytest.mark.usefixtures("init_integration")
async def test_led_strip_dim_color(hass: HomeAssistant, gateway: FakeGateway) -> None:
    """Test that a strip set to a dim color can be raised to its full brightness."""
    await _async_turn_on(
        hass, LED_STRIP, rgbww_color=(0, 0, 0, 100, 40), brightness=128
    )
    state = hass.states.get(LED_STRIP)
    assert state.attributes[LightEntityStateAttribute.BRIGHTNESS] == 50
    assert state.attributes[LightEntityStateAttribute.RGBWW_COLOR] == (
        0,
        0,
        0,
        255,
        102,
    )

    await _async_turn_on(hass, LED_STRIP, brightness=255)

    assert gateway.actions() == [
        *_channel_actions(0, 0, 0, 50, 20),
        *_channel_actions(0, 0, 0, 255, 102),
    ]


@pytest.mark.usefixtures("init_integration")
async def test_led_strip_dimmest_color(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """Test that a dim color is still lit at the lowest brightness."""
    await _async_turn_on(hass, LED_STRIP, rgbww_color=(10, 0, 0, 0, 0), brightness=1)

    state = hass.states.get(LED_STRIP)
    assert state.attributes[LightEntityStateAttribute.BRIGHTNESS] == 1
    assert gateway.actions() == _channel_actions(1, 0, 0, 0, 1)


@pytest.mark.usefixtures("init_integration")
async def test_led_strip_black(hass: HomeAssistant, gateway: FakeGateway) -> None:
    """Test that a brightness lights a strip whose color was set to black."""
    await _async_turn_on(hass, LED_STRIP, rgbww_color=(0, 0, 0, 0, 0))

    await _async_turn_on(hass, LED_STRIP, brightness=128)

    assert gateway.actions() == [
        *_channel_actions(0, 0, 0, 0, 1),
        *_channel_actions(128, 128, 128, 128, 128),
    ]


@pytest.mark.parametrize(
    "responses",
    [
        pytest.param([HTTPStatus.SERVICE_UNAVAILABLE, ""], id="switch"),
        pytest.param(["", "", HTTPStatus.SERVICE_UNAVAILABLE, ""], id="channel"),
    ],
)
async def test_led_strip_failure(
    hass: HomeAssistant,
    gateway: FakeGateway,
    init_integration: MockConfigEntry,
    responses: list[GatewayResponse],
) -> None:
    """Test that a strip keeps its color when another one could not be written."""
    gateway.set(STATE_REQUEST, _strip_state(False, 200, 100, 0, 0, 0))
    await init_integration.runtime_data.light.async_refresh_device(LED_STRIP_KEY)
    gateway.set(ACTION_REQUEST, responses)
    with pytest.raises(HomeAssistantError):
        await _async_turn_on(hass, LED_STRIP, rgbww_color=(0, 0, 255, 0, 10))
    assert hass.states.get(LED_STRIP).state == STATE_OFF

    await _async_turn_on(hass, LED_STRIP, brightness=100)

    assert gateway.actions()[-6:] == [
        SWITCH_ON_STRIP,
        *_channel_actions(100, 50, 0, 0, 25),
    ]


@pytest.mark.parametrize(
    ("service", "data", "expected"),
    [
        pytest.param(
            LightService.TURN_ON, {"brightness": 50}, STATE_ON, id="brightness"
        ),
        pytest.param(LightService.TURN_ON, {}, STATE_ON, id="switch on"),
        pytest.param(LightService.TURN_OFF, {}, STATE_OFF, id="switch off"),
    ],
)
async def test_led_strip_failure_after_command(
    hass: HomeAssistant,
    gateway: FakeGateway,
    init_integration: MockConfigEntry,
    service: LightService,
    data: dict[str, int],
    expected: str,
) -> None:
    """Test that a failure keeps the state set since the last snapshot."""
    gateway.set(STATE_REQUEST, _strip_state(False, 200, 100, 0, 0, 0))
    await init_integration.runtime_data.light.async_refresh_device(LED_STRIP_KEY)
    await _async_turn_on(hass, LED_STRIP, rgbww_color=(0, 0, 255, 0, 10))
    known_state = hass.states.get(LED_STRIP)
    gateway.set(ACTION_REQUEST, HTTPStatus.SERVICE_UNAVAILABLE)
    changes = async_capture_events(hass, EVENT_STATE_CHANGED)

    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            LIGHT_DOMAIN, service, {ATTR_ENTITY_ID: LED_STRIP, **data}, blocking=True
        )

    state = hass.states.get(LED_STRIP)
    assert (state.state, state.attributes) == (STATE_ON, known_state.attributes)
    # The older state of the snapshot is not published meanwhile.
    assert {change.data["new_state"].state for change in changes} <= {
        STATE_ON,
        expected,
    }


@pytest.mark.usefixtures("init_integration")
async def test_dimmer_failure(hass: HomeAssistant, gateway: FakeGateway) -> None:
    """Test that a dimmer keeps its brightness when another one is refused."""
    await hass.services.async_call(
        LIGHT_DOMAIN, LightService.TURN_OFF, {ATTR_ENTITY_ID: DIMMER}, blocking=True
    )
    await _async_turn_on(hass, DIMMER, brightness=102)
    gateway.set(ACTION_REQUEST, HTTPStatus.SERVICE_UNAVAILABLE)

    with pytest.raises(HomeAssistantError):
        await _async_turn_on(hass, DIMMER, brightness=255)

    state = hass.states.get(DIMMER)
    assert state.attributes[LightEntityStateAttribute.BRIGHTNESS] == 102


@pytest.mark.parametrize(
    ("response", "message"),
    [
        pytest.param(
            HTTPStatus.SERVICE_UNAVAILABLE,
            f"The gateway at {HOST} sent an answer that Home Assistant cannot use",
            id="http error",
        ),
        pytest.param(
            BrokenBody(TimeoutError()),
            f"The gateway at {HOST} did not answer within 10 seconds",
            id="stalled body",
        ),
        pytest.param(
            BrokenBody(ClientPayloadError()),
            f"The gateway at {HOST} cannot be reached",
            id="interrupted body",
        ),
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_action_failure(
    hass: HomeAssistant,
    gateway: FakeGateway,
    caplog: pytest.LogCaptureFixture,
    response: GatewayResponse,
    message: str,
) -> None:
    """Test that a failed action tells its cause and restores the reported state."""
    caplog.set_level(logging.DEBUG, "custom_components.lifedomus")
    gateway.set(ACTION_REQUEST, response)

    with pytest.raises(HomeAssistantError, match=message):
        await _async_turn_on(hass, ON_OFF_LIGHT)

    assert hass.states.get(ON_OFF_LIGHT).state == STATE_OFF
    assert f"Request to {HOST} failed: " in caplog.text
    assert f"Action CLSID-ACTION-ON failed on {ON_OFF_LIGHT}" in caplog.text


async def test_action_identity_changed(
    hass: HomeAssistant,
    tls: FakeTLS,
    init_integration: MockConfigEntry,
    issue_registry: ir.IssueRegistry,
) -> None:
    """Test that the repair named by the error exists before the next poll."""
    issue_id = f"identity_changed_{init_integration.entry_id}"
    assert not issue_registry.async_get_issue(DOMAIN, issue_id)
    tls.certificate = NEW_CERTIFICATE

    with pytest.raises(HomeAssistantError, match="Settings > System > Repairs"):
        await _async_turn_on(hass, ON_OFF_LIGHT)

    assert issue_registry.async_get_issue(DOMAIN, issue_id)


async def test_action_password_refused(
    hass: HomeAssistant, gateway: FakeGateway, init_integration: MockConfigEntry
) -> None:
    """Test that the password is asked for again before the next poll."""
    gateway.set(ACTION_REQUEST, HTTPStatus.FORBIDDEN)
    gateway.set("User/Login", "")

    with pytest.raises(HomeAssistantError, match="refused the saved password"):
        await _async_turn_on(hass, ON_OFF_LIGHT)
    await hass.async_block_till_done()

    [flow] = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert flow["context"]["entry_id"] == init_integration.entry_id
    assert flow["step_id"] == "reauth_confirm"
