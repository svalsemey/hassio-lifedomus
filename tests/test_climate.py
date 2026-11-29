"""Tests for the Lifedomus climate entities."""

import pytest
from pytest_homeassistant.common import MockConfigEntry, snapshot_platform
from syrupy.assertion import SnapshotAssertion

from homeassistant.components.climate import (
    ATTR_HVAC_MODE,
    ATTR_PRESET_MODE,
    DOMAIN as CLIMATE_DOMAIN,
    PRESET_COMFORT,
    PRESET_HOME,
    SERVICE_SET_HVAC_MODE,
    SERVICE_SET_PRESET_MODE,
    SERVICE_SET_TEMPERATURE,
    HVACMode,
)
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_TEMPERATURE,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    Platform,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .conftest import FakeGateway

DIRECT_SETPOINT = "climate.cellar_cellar"
SIX_POSITIONS = "climate.landing_landing"
HEAT_MODES = "climate.office_office"
VIRTUAL = "climate.living_room_living_room"
DIRECT_SETPOINT_KEY = "DEVC_00000000000000000000000000000000201"
SIX_POSITIONS_KEY = "DEVC_00000000000000000000000000000000202"
HEAT_MODES_KEY = "DEVC_00000000000000000000000000000000204"
VIRTUAL_KEY = "DEVC_00000000000000000000000000000000205"
SIX_POSITIONS_PROP = "CLSID-DEVC-PROP-ENVIRONMENTTHERMOSTAT-VA-SETPOINT-6POS"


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
        SERVICE_SET_TEMPERATURE,
        {ATTR_ENTITY_ID: DIRECT_SETPOINT, ATTR_TEMPERATURE: 18.3},
    )
    assert hass.states.get(DIRECT_SETPOINT).attributes[ATTR_TEMPERATURE] == 18.5

    await _async_call(hass, SERVICE_TURN_OFF, {ATTR_ENTITY_ID: DIRECT_SETPOINT})
    assert hass.states.get(DIRECT_SETPOINT).state == HVACMode.OFF

    # Re-sending the setpoint is the only way to resume heating.
    await _async_call(hass, SERVICE_TURN_ON, {ATTR_ENTITY_ID: DIRECT_SETPOINT})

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
        SERVICE_SET_PRESET_MODE,
        {ATTR_ENTITY_ID: SIX_POSITIONS, ATTR_PRESET_MODE: PRESET_COMFORT},
    )
    assert hass.states.get(SIX_POSITIONS).state == HVACMode.HEAT

    await _async_call(
        hass,
        SERVICE_SET_HVAC_MODE,
        {ATTR_ENTITY_ID: SIX_POSITIONS, ATTR_HVAC_MODE: HVACMode.OFF},
    )
    assert hass.states.get(SIX_POSITIONS).state == HVACMode.OFF

    await _async_call(hass, SERVICE_TURN_ON, {ATTR_ENTITY_ID: SIX_POSITIONS})

    state = hass.states.get(SIX_POSITIONS)
    assert state.state == HVACMode.HEAT
    assert state.attributes[ATTR_PRESET_MODE] == PRESET_COMFORT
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
        SERVICE_SET_PRESET_MODE,
        {ATTR_ENTITY_ID: HEAT_MODES, ATTR_PRESET_MODE: PRESET_HOME},
    )
    await _async_call(
        hass,
        SERVICE_SET_HVAC_MODE,
        {ATTR_ENTITY_ID: HEAT_MODES, ATTR_HVAC_MODE: HVACMode.HEAT},
    )

    assert hass.states.get(HEAT_MODES).attributes[ATTR_PRESET_MODE] == PRESET_HOME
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
    await _async_call(hass, SERVICE_TURN_OFF, {ATTR_ENTITY_ID: VIRTUAL})
    assert hass.states.get(VIRTUAL).state == HVACMode.OFF

    await _async_call(hass, SERVICE_TURN_ON, {ATTR_ENTITY_ID: VIRTUAL})

    assert hass.states.get(VIRTUAL).state == HVACMode.HEAT
    regulation = "CLSID-DEVC-PROP-THERMOSTAT-REGULATION-SW"
    assert gateway.actions() == [
        (VIRTUAL_KEY, regulation, "CLSID-ACTION-OFF", None),
        (VIRTUAL_KEY, regulation, "CLSID-ACTION-ON", None),
    ]
