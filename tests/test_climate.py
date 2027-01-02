"""Tests for the Lifedomus climate entities."""

from datetime import timedelta
from http import HTTPStatus
from unittest.mock import patch

from custom_components.lifedomus.const import (
    DOMAIN,
    LD_POLL_INTERVAL_S,
    LdDeviceCategory,
)
from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
    load_fixture,
    snapshot_platform,
)
from syrupy.assertion import SnapshotAssertion

from homeassistant.components.climate import (
    DOMAIN as CLIMATE_DOMAIN,
    PRESET_COMFORT,
    PRESET_HOME,
    ClimateEntityCapabilityAttribute,
    ClimateEntityFeature,
    ClimateEntityStateAttribute,
    ClimateService,
    ClimateServiceArgument,
    HVACAction,
    HVACMode,
)
from homeassistant.components.scene import DOMAIN as SCENE_DOMAIN
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_SUPPORTED_FEATURES,
    EVENT_STATE_CHANGED,
    SERVICE_TURN_ON,
    STATE_UNKNOWN,
    Platform,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

from .conftest import FakeGateway, GatewayResponse

DIRECT_SETPOINT = "climate.cellar_cellar"
SIX_POSITIONS = "climate.landing_landing"
HEAT_MODES = "climate.office_office"
VIRTUAL = "climate.living_room_living_room"
DIRECT_SETPOINT_KEY = "DEVC_00000000000000000000000000000000201"
SIX_POSITIONS_KEY = "DEVC_00000000000000000000000000000000202"
HEAT_MODES_KEY = "DEVC_00000000000000000000000000000000204"
VIRTUAL_KEY = "DEVC_00000000000000000000000000000000205"
SIX_POSITIONS_PROP = "CLSID-DEVC-PROP-ENVIRONMENTTHERMOSTAT-VA-SETPOINT-6POS"
GUEST_ROOM = "climate.guest_room_guest_room"
GUEST_ROOM_KEY = "DEVC_00000000000000000000000000000000209"
HEAT_DEMAND_KEY = "DEVC_00000000000000000000000000000000206"
CLIMATES = f"Mobile/GetDevicesFromCatg/{LdDeviceCategory.ACTUATOR_CLIMATECONTROL}"
REGULATION = "<state_clsid>CLSID-STATE-REGULATION-ON</state_clsid>"
SETPOINT = ("ENVIRONMENTTHERMOSTAT-VA-GENERALCONST", "VALUE")
STOP = ("ENVIRONMENTTHERMOSTAT-STOP", "OFF")
REGULATION_ON = ("THERMOSTAT-REGULATION-SW", "ON")
REGULATION_OFF = ("THERMOSTAT-REGULATION-SW", "OFF")
SIX_POSITIONS_COMFORT = (
    "ENVIRONMENTTHERMOSTAT-VA-SETPOINT-6POS",
    "SETPOINT-6POS-COMFORT",
)
SIX_POSITIONS_STOP = ("ENVIRONMENTTHERMOSTAT-VA-SETPOINT-6POS", "SETPOINT-6POS-STOP")
HEAT_MODE_ECO = ("ENVIRONMENTTHERMOSTAT-VA-HEATMODE", "HEATMODE-ECONOMIC")


@pytest.fixture
def platforms() -> list[Platform]:
    """Set up the climate platform only."""
    return [Platform.CLIMATE]


async def _async_call(hass: HomeAssistant, service: str, data: dict) -> None:
    """Call a climate action and wait for it."""
    await hass.services.async_call(CLIMATE_DOMAIN, service, data, blocking=True)


@pytest.mark.usefixtures("init_integration")
async def test_entities(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    snapshot: SnapshotAssertion,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test the climate entities and their states."""
    await snapshot_platform(hass, entity_registry, snapshot, mock_config_entry.entry_id)


@pytest.mark.usefixtures("init_integration")
async def test_direct_setpoint(hass: HomeAssistant, gateway: FakeGateway) -> None:
    """Test the setpoint, rounded to the step, and the stop property."""
    await _async_call(
        hass,
        ClimateService.SET_TEMPERATURE,
        {ATTR_ENTITY_ID: DIRECT_SETPOINT, ClimateServiceArgument.TEMPERATURE: 18.3},
    )
    assert (
        hass.states.get(DIRECT_SETPOINT).attributes[
            ClimateEntityStateAttribute.TARGET_TEMPERATURE
        ]
        == 18.5
    )

    await _async_call(hass, ClimateService.TURN_OFF, {ATTR_ENTITY_ID: DIRECT_SETPOINT})
    assert hass.states.get(DIRECT_SETPOINT).state == HVACMode.OFF

    # Re-sending the setpoint is the only way to resume heating.
    await _async_call(hass, ClimateService.TURN_ON, {ATTR_ENTITY_ID: DIRECT_SETPOINT})

    assert hass.states.get(DIRECT_SETPOINT).state == HVACMode.HEAT
    setpoint = "<args><arg><name>temperature</name><value>18.5</value></arg></args>"
    general_setpoint = "CLSID-DEVC-PROP-ENVIRONMENTTHERMOSTAT-VA-GENERALCONST"
    assert gateway.actions() == [
        (DIRECT_SETPOINT_KEY, general_setpoint, "CLSID-ACTION-VALUE", setpoint),
        (
            DIRECT_SETPOINT_KEY,
            "CLSID-DEVC-PROP-ENVIRONMENTTHERMOSTAT-STOP",
            "CLSID-ACTION-OFF",
            None,
        ),
        (DIRECT_SETPOINT_KEY, general_setpoint, "CLSID-ACTION-VALUE", setpoint),
    ]


@pytest.mark.usefixtures("init_integration")
async def test_six_positions(hass: HomeAssistant, gateway: FakeGateway) -> None:
    """Test the presets and the stop position of a 6-position thermostat."""
    await _async_call(
        hass,
        ClimateService.SET_PRESET_MODE,
        {
            ATTR_ENTITY_ID: SIX_POSITIONS,
            ClimateServiceArgument.PRESET_MODE: PRESET_COMFORT,
        },
    )
    assert hass.states.get(SIX_POSITIONS).state == HVACMode.HEAT

    await _async_call(
        hass,
        ClimateService.SET_HVAC_MODE,
        {ATTR_ENTITY_ID: SIX_POSITIONS, ClimateServiceArgument.HVAC_MODE: HVACMode.OFF},
    )
    assert hass.states.get(SIX_POSITIONS).state == HVACMode.OFF

    await _async_call(hass, ClimateService.TURN_ON, {ATTR_ENTITY_ID: SIX_POSITIONS})

    state = hass.states.get(SIX_POSITIONS)
    assert state.state == HVACMode.HEAT
    assert state.attributes[ClimateEntityStateAttribute.PRESET_MODE] == PRESET_COMFORT
    assert gateway.actions() == [
        (
            SIX_POSITIONS_KEY,
            SIX_POSITIONS_PROP,
            "CLSID-ACTION-SETPOINT-6POS-COMFORT",
            None,
        ),
        (
            SIX_POSITIONS_KEY,
            SIX_POSITIONS_PROP,
            "CLSID-ACTION-SETPOINT-6POS-STOP",
            None,
        ),
        (
            SIX_POSITIONS_KEY,
            SIX_POSITIONS_PROP,
            "CLSID-ACTION-SETPOINT-6POS-COMFORT",
            None,
        ),
    ]


@pytest.mark.usefixtures("init_integration")
async def test_heat_modes(hass: HomeAssistant, gateway: FakeGateway) -> None:
    """Test the heat mode presets of a thermostat that cannot be switched off."""
    await _async_call(
        hass,
        ClimateService.SET_PRESET_MODE,
        {ATTR_ENTITY_ID: HEAT_MODES, ClimateServiceArgument.PRESET_MODE: PRESET_HOME},
    )
    await _async_call(
        hass,
        ClimateService.SET_HVAC_MODE,
        {ATTR_ENTITY_ID: HEAT_MODES, ClimateServiceArgument.HVAC_MODE: HVACMode.HEAT},
    )

    assert (
        hass.states.get(HEAT_MODES).attributes[ClimateEntityStateAttribute.PRESET_MODE]
        == PRESET_HOME
    )
    assert gateway.actions() == [
        (
            HEAT_MODES_KEY,
            "CLSID-DEVC-PROP-ENVIRONMENTTHERMOSTAT-VA-HEATMODE",
            "CLSID-ACTION-HEATMODE-REDUCED",
            None,
        )
    ]


@pytest.mark.usefixtures("init_integration")
async def test_virtual_thermostat(hass: HomeAssistant, gateway: FakeGateway) -> None:
    """Test the regulation switch of a virtual thermostat."""
    await _async_call(hass, ClimateService.TURN_OFF, {ATTR_ENTITY_ID: VIRTUAL})
    assert hass.states.get(VIRTUAL).state == HVACMode.OFF

    await _async_call(hass, ClimateService.TURN_ON, {ATTR_ENTITY_ID: VIRTUAL})

    assert hass.states.get(VIRTUAL).state == HVACMode.HEAT
    regulation = "CLSID-DEVC-PROP-THERMOSTAT-REGULATION-SW"
    assert gateway.actions() == [
        (VIRTUAL_KEY, regulation, "CLSID-ACTION-OFF", None),
        (VIRTUAL_KEY, regulation, "CLSID-ACTION-ON", None),
    ]


def _thermostat(states: dict[str, str], *actions: tuple[str, str]) -> str:
    """Return the response of a gateway with one thermostat.

    The prefixes of the states, properties and actions are left out.
    """
    return (
        "<return><device>"
        f"<device_key>{GUEST_ROOM_KEY}</device_key>"
        "<device_clsid>CLSID-DEVC-A-CC03</device_clsid>"
        "<room_label>Guest room</room_label><label>Guest room</label><states>"
        + "".join(
            f"<state><state_clsid>CLSID-STATE-{state}</state_clsid>"
            f"<values><value><value>{value}</value></value></values></state>"
            for state, value in states.items()
        )
        + "</states><actions>"
        + "".join(
            f"<action><prop_clsid>CLSID-DEVC-PROP-{prop}</prop_clsid>"
            f"<action_clsid>CLSID-ACTION-{action}</action_clsid></action>"
            for prop, action in actions
        )
        + "</actions></device></return>"
    )


def _sent(gateway: FakeGateway) -> list[tuple[str, str, str | None]]:
    """Return the actions sent to the thermostat, without prefixes."""
    return [
        (
            prop.removeprefix("CLSID-DEVC-PROP-"),
            action.removeprefix("CLSID-ACTION-"),
            descriptor and descriptor.split("<value>")[1].split("</value>")[0],
        )
        for _, prop, action, descriptor in gateway.actions()
    ]


@pytest.mark.parametrize(
    ("gateway_overrides", "expected"),
    [
        pytest.param(
            {CLIMATES: _thermostat({"SETPOINT-6POS": ""}, SIX_POSITIONS_STOP)},
            STATE_UNKNOWN,
            id="position not reported",
        ),
        pytest.param(
            {CLIMATES: _thermostat({"SETPOINT-6POS": "NEW"}, SIX_POSITIONS_STOP)},
            HVACMode.HEAT,
            id="position without preset",
        ),
        pytest.param(
            {
                CLIMATES: _thermostat(
                    {"REGULATION-ON": "", "THERMOSTAT": "false"},
                    REGULATION_ON,
                    REGULATION_OFF,
                )
            },
            STATE_UNKNOWN,
            id="regulation not reported",
        ),
        pytest.param(
            {
                CLIMATES: _thermostat(
                    {"REGULATION-ON": "", "THERMOSTAT": "true"},
                    REGULATION_ON,
                    REGULATION_OFF,
                )
            },
            HVACMode.HEAT,
            id="regulation not reported while heating",
        ),
        pytest.param(
            {
                CLIMATES: _thermostat(
                    {"REGULATION-ON": "false", "HEATMODE": "HEATMODE_ECO"},
                    HEAT_MODE_ECO,
                    REGULATION_ON,
                    REGULATION_OFF,
                )
            },
            HVACMode.OFF,
            id="heat mode with the regulation off",
        ),
        pytest.param(
            {
                CLIMATES: _thermostat(
                    {"REGULATION-ON": "true", "HEATMODE": ""},
                    HEAT_MODE_ECO,
                    REGULATION_ON,
                    REGULATION_OFF,
                )
            },
            HVACMode.HEAT,
            id="heat mode not reported with the regulation on",
        ),
        pytest.param(
            {CLIMATES: _thermostat({"THERMOSTAT": "false"}, SETPOINT, STOP)},
            HVACMode.OFF,
            id="stopped",
        ),
        pytest.param(
            {
                CLIMATES: _thermostat(
                    {"THERMOSTAT": "false", "HEATMODE": "HEATMODE_ECO"},
                    HEAT_MODE_ECO,
                    STOP,
                )
            },
            HVACMode.OFF,
            id="stopped with a heat mode",
        ),
        pytest.param(
            {
                CLIMATES: _thermostat(
                    {"THERMOSTAT": "false", "REGULATION-ON": "true"}, SETPOINT, STOP
                )
            },
            HVACMode.HEAT,
            id="idle with the regulation on",
        ),
        pytest.param(
            {CLIMATES: _thermostat({}, SETPOINT, STOP)},
            STATE_UNKNOWN,
            id="running state not reported",
        ),
        pytest.param(
            {CLIMATES: _thermostat({"THERMOSTAT": "false"}, SETPOINT)},
            HVACMode.HEAT,
            id="heat-only and idle",
        ),
        pytest.param(
            {CLIMATES: _thermostat({"HEATMODE": ""}, HEAT_MODE_ECO)},
            HVACMode.HEAT,
            id="heat-only without heat mode",
        ),
        pytest.param(
            {CLIMATES: _thermostat({"SETPOINT-6POS": "STOP"}, SIX_POSITIONS_COMFORT)},
            HVACMode.OFF,
            id="stopped without stop action",
        ),
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_hvac_mode(hass: HomeAssistant, expected: str) -> None:
    """Test the mode read from the reported states, unknown when they do not tell it."""
    assert hass.states.get(GUEST_ROOM).state == expected


@pytest.mark.parametrize(
    ("gateway_overrides", "hvac_modes", "preset_modes", "features"),
    [
        pytest.param(
            {
                CLIMATES: _thermostat(
                    {"SETPOINT-6POS": "COMFORT"}, SIX_POSITIONS_COMFORT
                )
            },
            [HVACMode.HEAT],
            [PRESET_COMFORT],
            ClimateEntityFeature.PRESET_MODE,
            id="comfort only",
        ),
        pytest.param(
            {CLIMATES: _thermostat({"SETPOINT-6POS": "COMFORT"}, SIX_POSITIONS_STOP)},
            [HVACMode.HEAT, HVACMode.OFF],
            None,
            ClimateEntityFeature.TURN_OFF,
            id="stop only",
        ),
        pytest.param(
            {CLIMATES: _thermostat({"SETPOINT-6POS": "STOP"}, SIX_POSITIONS_COMFORT)},
            [HVACMode.HEAT, HVACMode.OFF],
            [PRESET_COMFORT],
            ClimateEntityFeature.PRESET_MODE,
            id="stopped without stop action",
        ),
        pytest.param(
            {CLIMATES: _thermostat({"THERMOSTAT": "true"}, STOP, SETPOINT)},
            [HVACMode.HEAT, HVACMode.OFF],
            None,
            ClimateEntityFeature.TURN_ON
            | ClimateEntityFeature.TURN_OFF
            | ClimateEntityFeature.TARGET_TEMPERATURE,
            id="stop and setpoint",
        ),
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_capabilities(
    hass: HomeAssistant,
    hvac_modes: list[HVACMode],
    preset_modes: list[str] | None,
    features: ClimateEntityFeature,
) -> None:
    """Test that a thermostat only offers the actions given by the gateway."""
    attributes = hass.states.get(GUEST_ROOM).attributes

    assert attributes[ClimateEntityCapabilityAttribute.HVAC_MODES] == hvac_modes
    assert attributes.get(ClimateEntityCapabilityAttribute.PRESET_MODES) == preset_modes
    assert attributes[ATTR_SUPPORTED_FEATURES] == features


@pytest.mark.parametrize(
    ("gateway_overrides", "service", "data", "message"),
    [
        pytest.param(
            {CLIMATES: _thermostat({"SETPOINT-6POS": "STOP"}, SIX_POSITIONS_STOP)},
            ClimateService.SET_HVAC_MODE,
            {ClimateServiceArgument.HVAC_MODE: HVACMode.HEAT},
            "HVAC mode heat is not valid",
            id="no way to switch on",
        ),
        pytest.param(
            {CLIMATES: _thermostat({"THERMOSTAT": "false"}, HEAT_MODE_ECO, STOP)},
            ClimateService.SET_HVAC_MODE,
            {ClimateServiceArgument.HVAC_MODE: HVACMode.HEAT},
            "HVAC mode heat is not valid",
            id="presets without comfort",
        ),
        pytest.param(
            {CLIMATES: _thermostat({"THERMOSTAT": "false"}, STOP, SETPOINT)},
            ClimateService.TURN_ON,
            {},
            f"{GUEST_ROOM} cannot be turned on",
            id="unknown setpoint",
        ),
        pytest.param(
            {CLIMATES: _thermostat({}, SETPOINT)},
            ClimateService.SET_TEMPERATURE,
            {
                ClimateServiceArgument.TEMPERATURE: 20,
                ClimateServiceArgument.HVAC_MODE: HVACMode.OFF,
            },
            "HVAC mode off is not valid",
            id="temperature with a mode not offered",
        ),
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_refused_call(
    hass: HomeAssistant,
    gateway: FakeGateway,
    service: ClimateService,
    data: dict[str, str | int],
    message: str,
) -> None:
    """Test that a call that cannot be honored raises without changing anything."""
    state = hass.states.get(GUEST_ROOM)

    with pytest.raises(ServiceValidationError, match=message):
        await _async_call(hass, service, {ATTR_ENTITY_ID: GUEST_ROOM, **data})

    assert gateway.actions() == []
    assert hass.states.get(GUEST_ROOM) == state


@pytest.mark.parametrize(
    "gateway_overrides",
    [
        pytest.param(
            {
                CLIMATES: _thermostat(
                    {"THERMOSTAT": "true", "SETPOINT-TEMPERATURE": "19,5"},
                    STOP,
                    SETPOINT,
                )
            },
            id="stop and setpoint",
        )
    ],
)
async def test_last_setpoint(
    hass: HomeAssistant, gateway: FakeGateway, init_integration: MockConfigEntry
) -> None:
    """Test that a thermostat is switched on with the last setpoint known."""
    climates = init_integration.runtime_data.climate
    gateway.set(
        CLIMATES,
        _thermostat(
            {"THERMOSTAT": "false", "SETPOINT-TEMPERATURE": ""}, STOP, SETPOINT
        ),
    )
    await climates.async_refresh()
    await _async_call(hass, ClimateService.TURN_ON, {ATTR_ENTITY_ID: GUEST_ROOM})
    assert hass.states.get(GUEST_ROOM).state == HVACMode.HEAT

    await _async_call(
        hass,
        ClimateService.SET_TEMPERATURE,
        {ATTR_ENTITY_ID: GUEST_ROOM, ClimateServiceArgument.TEMPERATURE: 21},
    )
    await climates.async_refresh()
    await _async_call(hass, ClimateService.TURN_ON, {ATTR_ENTITY_ID: GUEST_ROOM})

    assert _sent(gateway) == [
        (*SETPOINT, "19.5"),
        (*SETPOINT, "21.0"),
        (*SETPOINT, "21.0"),
    ]


@pytest.mark.parametrize(
    ("gateway_overrides", "hvac_mode"),
    [
        pytest.param(
            {CLIMATES: _thermostat({"THERMOSTAT": "true"}, STOP, SETPOINT)},
            HVACMode.HEAT,
            id="on with an unknown setpoint",
        ),
        pytest.param(
            {CLIMATES: _thermostat({"SETPOINT-6POS": "STOP"}, SIX_POSITIONS_COMFORT)},
            HVACMode.OFF,
            id="stopped without stop action",
        ),
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_current_mode(
    hass: HomeAssistant, gateway: FakeGateway, hvac_mode: HVACMode
) -> None:
    """Test that the current mode is accepted, even without any action giving it."""
    await _async_call(
        hass,
        ClimateService.SET_HVAC_MODE,
        {ATTR_ENTITY_ID: GUEST_ROOM, ClimateServiceArgument.HVAC_MODE: hvac_mode},
    )

    assert gateway.actions() == []
    assert hass.states.get(GUEST_ROOM).state == hvac_mode


@pytest.mark.parametrize(
    "gateway_overrides",
    [
        pytest.param(
            {CLIMATES: _thermostat({"SETPOINT-6POS": "STOP"}, SIX_POSITIONS_COMFORT)},
            id="stopped without stop action",
        )
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_no_way_to_switch_off(hass: HomeAssistant, gateway: FakeGateway) -> None:
    """Test that a stopped thermostat can be switched on, then no longer off."""
    data = {ATTR_ENTITY_ID: GUEST_ROOM}
    await _async_call(
        hass,
        ClimateService.SET_HVAC_MODE,
        {**data, ClimateServiceArgument.HVAC_MODE: HVACMode.HEAT},
    )

    with pytest.raises(ServiceValidationError, match="HVAC mode off is not valid"):
        await _async_call(
            hass,
            ClimateService.SET_HVAC_MODE,
            {**data, ClimateServiceArgument.HVAC_MODE: HVACMode.OFF},
        )

    assert hass.states.get(GUEST_ROOM).state == HVACMode.HEAT
    assert _sent(gateway) == [(*SIX_POSITIONS_COMFORT, None)]


@pytest.mark.parametrize(
    "gateway_overrides",
    [
        pytest.param(
            {CLIMATES: _thermostat({"THERMOSTAT": "false"}, STOP, SETPOINT)},
            id="stop and setpoint",
        )
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_refused_setpoint(hass: HomeAssistant, gateway: FakeGateway) -> None:
    """Test that a setpoint refused by the gateway is not the last one known."""
    gateway.set("CoreServices/ExecuteOneAction", HTTPStatus.SERVICE_UNAVAILABLE)
    with pytest.raises(HomeAssistantError):
        await _async_call(
            hass,
            ClimateService.SET_TEMPERATURE,
            {ATTR_ENTITY_ID: GUEST_ROOM, ClimateServiceArgument.TEMPERATURE: 20},
        )

    with pytest.raises(ServiceValidationError, match="cannot be turned on"):
        await _async_call(hass, ClimateService.TURN_ON, {ATTR_ENTITY_ID: GUEST_ROOM})

    assert hass.states.get(GUEST_ROOM).state == HVACMode.OFF


@pytest.mark.parametrize(
    ("gateway_overrides", "expected"),
    [
        pytest.param(
            {
                CLIMATES: _thermostat(
                    {"REGULATION-ON": "false"}, REGULATION_ON, REGULATION_OFF, SETPOINT
                )
            },
            HVACMode.OFF,
            id="regulation off",
        ),
        pytest.param(
            {
                CLIMATES: _thermostat(
                    {"SETPOINT-6POS": "STOP"},
                    SIX_POSITIONS_COMFORT,
                    SIX_POSITIONS_STOP,
                    SETPOINT,
                )
            },
            HVACMode.OFF,
            id="stop position",
        ),
        pytest.param(
            {CLIMATES: _thermostat({"THERMOSTAT": "false"}, STOP, SETPOINT)},
            HVACMode.HEAT,
            id="switched on by a setpoint",
        ),
        pytest.param(
            {CLIMATES: _thermostat({}, STOP, SETPOINT)},
            HVACMode.HEAT,
            id="unknown until a setpoint",
        ),
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_temperature_while_off(hass: HomeAssistant, expected: str) -> None:
    """Test the mode of a thermostat not known as on that receives a temperature."""
    await _async_call(
        hass,
        ClimateService.SET_TEMPERATURE,
        {ATTR_ENTITY_ID: GUEST_ROOM, ClimateServiceArgument.TEMPERATURE: 20},
    )

    assert hass.states.get(GUEST_ROOM).state == expected


@pytest.mark.parametrize(
    "gateway_overrides",
    [
        pytest.param(
            {CLIMATES: _thermostat({"THERMOSTAT": "false"}, STOP, SETPOINT)},
            id="stop and setpoint",
        )
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_temperature_and_off_while_off(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """Test that a thermostat asked to stay off is never shown on meanwhile."""
    changes = async_capture_events(hass, EVENT_STATE_CHANGED)

    await _async_call(
        hass,
        ClimateService.SET_TEMPERATURE,
        {
            ATTR_ENTITY_ID: GUEST_ROOM,
            ClimateServiceArgument.TEMPERATURE: 20,
            ClimateServiceArgument.HVAC_MODE: HVACMode.OFF,
        },
    )

    assert {change.data["new_state"].state for change in changes} == {HVACMode.OFF}
    assert _sent(gateway) == [(*SETPOINT, "20.0"), (*STOP, None)]


@pytest.mark.parametrize(
    ("gateway_overrides", "hvac_mode", "sent", "temperature"),
    [
        pytest.param(
            {CLIMATES: _thermostat({"THERMOSTAT": "true"}, STOP, SETPOINT)},
            HVACMode.OFF,
            [(*SETPOINT, "20.0"), (*STOP, None)],
            None,
            id="stopped after the setpoint",
        ),
        pytest.param(
            {
                CLIMATES: _thermostat(
                    {"REGULATION-ON": "true"}, REGULATION_ON, REGULATION_OFF, SETPOINT
                )
            },
            HVACMode.OFF,
            [(*SETPOINT, "20.0"), (*REGULATION_OFF, None)],
            20,
            id="switched off after the setpoint",
        ),
        pytest.param(
            {CLIMATES: _thermostat({"THERMOSTAT": "false"}, STOP, SETPOINT)},
            HVACMode.HEAT,
            [(*SETPOINT, "20.0")],
            20,
            id="switched on by the setpoint",
        ),
        pytest.param(
            {
                CLIMATES: _thermostat(
                    {"REGULATION-ON": "false"}, REGULATION_ON, REGULATION_OFF, SETPOINT
                )
            },
            HVACMode.HEAT,
            [(*REGULATION_ON, None), (*SETPOINT, "20.0")],
            20,
            id="switched on before the setpoint",
        ),
        pytest.param(
            {
                CLIMATES: _thermostat(
                    {"REGULATION-ON": ""}, REGULATION_ON, REGULATION_OFF, SETPOINT
                )
            },
            HVACMode.HEAT,
            [(*REGULATION_ON, None), (*SETPOINT, "20.0")],
            20,
            id="switched on when its mode is unknown",
        ),
        pytest.param(
            {
                CLIMATES: _thermostat(
                    {"SETPOINT-6POS": "REDUCED"},
                    SIX_POSITIONS_COMFORT,
                    SIX_POSITIONS_STOP,
                    SETPOINT,
                )
            },
            HVACMode.HEAT,
            [(*SETPOINT, "20.0")],
            20,
            id="preset kept when already on",
        ),
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_temperature_with_hvac_mode(
    hass: HomeAssistant,
    gateway: FakeGateway,
    hvac_mode: HVACMode,
    sent: list[tuple[str, str, str | None]],
    temperature: int | None,
) -> None:
    """Test a target temperature given together with an HVAC mode."""
    await _async_call(
        hass,
        ClimateService.SET_TEMPERATURE,
        {
            ATTR_ENTITY_ID: GUEST_ROOM,
            ClimateServiceArgument.TEMPERATURE: 20,
            ClimateServiceArgument.HVAC_MODE: hvac_mode,
        },
    )

    state = hass.states.get(GUEST_ROOM)
    assert state.state == hvac_mode
    assert (
        state.attributes[ClimateEntityStateAttribute.TARGET_TEMPERATURE] == temperature
    )
    assert _sent(gateway) == sent


@pytest.mark.parametrize(
    "gateway_overrides",
    [
        pytest.param(
            {
                CLIMATES: _thermostat(
                    {"THERMOSTAT": "false", "SETPOINT-TEMPERATURE": "19"},
                    STOP,
                    SETPOINT,
                )
            },
            id="stop and setpoint",
        )
    ],
)
async def test_scene_of_stopped_thermostat(
    hass: HomeAssistant, gateway: FakeGateway, init_integration: MockConfigEntry
) -> None:
    """Test that a scene created while a thermostat is stopped stops it again."""
    assert await async_setup_component(hass, SCENE_DOMAIN, {})
    await hass.async_block_till_done()
    await hass.services.async_call(
        SCENE_DOMAIN,
        "create",
        {"scene_id": "night", "snapshot_entities": [GUEST_ROOM]},
        blocking=True,
    )
    await _async_call(hass, ClimateService.TURN_ON, {ATTR_ENTITY_ID: GUEST_ROOM})
    state = hass.states.get(GUEST_ROOM)
    assert state.state == HVACMode.HEAT
    assert state.attributes[ClimateEntityStateAttribute.TARGET_TEMPERATURE] == 19

    await hass.services.async_call(
        SCENE_DOMAIN, SERVICE_TURN_ON, {ATTR_ENTITY_ID: "scene.night"}, blocking=True
    )

    state = hass.states.get(GUEST_ROOM)
    assert state.state == HVACMode.OFF
    assert state.attributes[ClimateEntityStateAttribute.TARGET_TEMPERATURE] is None
    assert _sent(gateway) == [(*SETPOINT, "19.0"), (*STOP, None)]


def _setpoint_device(descriptor: str) -> dict[str, str]:
    """Return a gateway override with one direct setpoint thermostat."""
    return {
        CLIMATES: _thermostat({}, SETPOINT).replace(
            "</action_clsid>", f"</action_clsid>{descriptor}"
        )
    }


def _descriptor(parameter: str) -> str:
    """Return an escaped action descriptor holding one parameter."""
    return (
        "<descriptor>&lt;actionType name=&quot;SetGeneralConsigneTemperature&quot;&gt;"
        f"{parameter}&lt;/actionType&gt;</descriptor>"
    )


def _limits(minimum: str, maximum: str) -> str:
    """Return the descriptor of a setpoint action with the given limits."""
    return _descriptor(
        f"&lt;parameter name=&quot;temperature&quot; min=&quot;{minimum}&quot; "
        f"max=&quot;{maximum}&quot; /&gt;"
    )


@pytest.mark.parametrize(
    ("gateway_overrides", "limits"),
    [
        pytest.param(_setpoint_device(""), (5.0, 30.0), id="no descriptor"),
        pytest.param(
            _setpoint_device(_limits("8", "27.5")), (8.0, 27.5), id="both limits"
        ),
        pytest.param(
            _setpoint_device(_limits("null", "28")), (5.0, 28.0), id="no minimum"
        ),
        pytest.param(
            _setpoint_device(_limits("NaN", "Infinity")), (5.0, 30.0), id="not finite"
        ),
        pytest.param(
            _setpoint_device(
                _descriptor(
                    "&lt;parameter name=&quot;speed&quot; min=&quot;1&quot; "
                    "max=&quot;3&quot; /&gt;"
                )
            ),
            (5.0, 30.0),
            id="other parameter",
        ),
        pytest.param(
            _setpoint_device(
                "<descriptor>&lt;actionType&gt;&lt;parameter name=&quot;temperature&quot;"
                " min=&quot;12&quot; max=&quot;26.5&quot;&gt;</descriptor>"
            ),
            (12.0, 26.5),
            id="malformed descriptor",
        ),
        pytest.param(
            _setpoint_device(
                "<descriptor>&lt;!DOCTYPE a [&lt;!ENTITY b &quot;c&quot;&gt;]&gt;"
                "&lt;parameter name=&quot;temperature&quot; min=&quot;12&quot;"
                " max=&quot;26.5&quot; /&gt;</descriptor>"
            ),
            (12.0, 26.5),
            id="forbidden xml",
        ),
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_setpoint_limits(
    hass: HomeAssistant, limits: tuple[float, float]
) -> None:
    """Test the setpoint limits read from the action descriptor, with defaults."""
    state = hass.states.get(GUEST_ROOM)

    assert state.state == HVACMode.HEAT
    assert (
        state.attributes[ClimateEntityCapabilityAttribute.MIN_TEMP],
        state.attributes[ClimateEntityCapabilityAttribute.MAX_TEMP],
    ) == limits


@pytest.mark.parametrize(
    "gateway_overrides",
    [
        {
            CLIMATES: load_fixture("devices_climate.xml").replace(
                f"{REGULATION}<type>BOOLEAN</type><values><value><index>0</index>"
                "<value>true</value>",
                f"{REGULATION}<type>BOOLEAN</type><values><value><index>0</index>"
                "<value>false</value>",
            )
        }
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_regulation_off(hass: HomeAssistant) -> None:
    """Test a virtual thermostat whose regulation is off."""
    state = hass.states.get(VIRTUAL)

    assert state.state == HVACMode.OFF
    assert state.attributes[ClimateEntityStateAttribute.HVAC_ACTION] == HVACAction.OFF


@pytest.mark.parametrize(
    "first_response",
    [
        pytest.param(load_fixture("devices_climate.xml"), id="read at startup"),
        pytest.param(HTTPStatus.SERVICE_UNAVAILABLE, id="read later"),
    ],
)
async def test_heat_demand_climate_removed(
    hass: HomeAssistant,
    gateway: FakeGateway,
    mock_config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    freezer: FrozenDateTimeFactory,
    first_response: GatewayResponse,
) -> None:
    """Test that a climate entity left for a heat demand indicator is removed."""
    gateway.load_devices()
    gateway.set(CLIMATES, [first_response, gateway.responses[CLIMATES]])
    mock_config_entry.add_to_hass(hass)
    entity_registry.async_get_or_create(
        CLIMATE_DOMAIN, DOMAIN, HEAT_DEMAND_KEY, config_entry=mock_config_entry
    )

    with patch("custom_components.lifedomus._PLATFORMS", [Platform.CLIMATE]):
        await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=LD_POLL_INTERVAL_S))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert (
        entity_registry.async_get_entity_id(CLIMATE_DOMAIN, DOMAIN, HEAT_DEMAND_KEY)
        is None
    )
