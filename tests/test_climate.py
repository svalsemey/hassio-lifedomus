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
    ClimateEntityStateAttribute,
    ClimateService,
    ClimateServiceArgument,
    HVACAction,
    HVACMode,
)
from homeassistant.const import ATTR_ENTITY_ID, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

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


def _setpoint_device(descriptor: str) -> dict[str, str]:
    """Return a gateway override with one direct setpoint thermostat."""
    return {
        CLIMATES: (
            "<return><device>"
            f"<device_key>{GUEST_ROOM_KEY}</device_key>"
            "<device_clsid>CLSID-DEVC-A-CC03</device_clsid>"
            "<room_label>Guest room</room_label><label>Guest room</label><states/>"
            "<actions><action>"
            "<prop_clsid>CLSID-DEVC-PROP-ENVIRONMENTTHERMOSTAT-VA-GENERALCONST</prop_clsid>"
            f"<action_clsid>CLSID-ACTION-VALUE</action_clsid>{descriptor}"
            "</action></actions></device></return>"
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
