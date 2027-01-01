"""Tests for the Lifedomus alarm zone switches."""

from custom_components.lifedomus.const import CONF_ALARM_CODE, DOMAIN
import pytest
from pytest_homeassistant.common import MockConfigEntry, snapshot_platform
from syrupy.assertion import SnapshotAssertion

from homeassistant.components.switch import DOMAIN as SWITCH_DOMAIN, SwitchService
from homeassistant.const import (
    ATTR_ENTITY_ID,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    Platform,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .conftest import ALARM_CODE, ALARM_DEVICE_KEY, ENTRY_DATA, FakeGateway

INDOOR_ZONE = "switch.alarm_panel_indoor_zone"


@pytest.fixture
def platforms() -> list[Platform]:
    """Set up the switch platform only."""
    return [Platform.SWITCH]


@pytest.mark.usefixtures("init_integration")
async def test_entities(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    snapshot: SnapshotAssertion,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test the alarm zone entities and their states."""
    await snapshot_platform(hass, entity_registry, snapshot, mock_config_entry.entry_id)


@pytest.mark.usefixtures("init_integration")
async def test_zone_switch(hass: HomeAssistant, gateway: FakeGateway) -> None:
    """Test enabling and disabling a zone with its index and the access code."""
    await hass.services.async_call(
        SWITCH_DOMAIN,
        SwitchService.TURN_ON,
        {ATTR_ENTITY_ID: INDOOR_ZONE},
        blocking=True,
    )
    assert hass.states.get(INDOOR_ZONE).state == STATE_ON

    await hass.services.async_call(
        SWITCH_DOMAIN,
        SwitchService.TURN_OFF,
        {ATTR_ENTITY_ID: INDOOR_ZONE},
        blocking=True,
    )

    assert hass.states.get(INDOOR_ZONE).state == STATE_OFF
    descriptor = (
        "<args><arg><name>index</name><value>1</value></arg>"
        f"<arg><name>password</name><value>{ALARM_CODE}</value></arg></args>"
    )
    assert gateway.actions() == [
        (
            ALARM_DEVICE_KEY,
            "CLSID-DEVC-PROP-ALARM-ZONE-SW",
            "CLSID-ACTION-ALARM-ZONE-ENABLE",
            descriptor,
        ),
        (
            ALARM_DEVICE_KEY,
            "CLSID-DEVC-PROP-ALARM-ZONE-SW",
            "CLSID-ACTION-ALARM-ZONE-DISABLE",
            descriptor,
        ),
    ]


async def test_zone_switch_without_code(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """Test that without stored alarm code, the zone switches are unavailable and send nothing."""
    gateway.load_devices()
    entry = MockConfigEntry(domain=DOMAIN, data=ENTRY_DATA | {CONF_ALARM_CODE: ""})
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    await hass.services.async_call(
        SWITCH_DOMAIN,
        SwitchService.TURN_ON,
        {ATTR_ENTITY_ID: INDOOR_ZONE},
        blocking=True,
    )

    assert hass.states.get(INDOOR_ZONE).state == STATE_UNAVAILABLE
    assert not gateway.actions()
