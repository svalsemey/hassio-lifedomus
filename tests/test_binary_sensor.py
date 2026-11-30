"""Tests for the Lifedomus binary sensors."""

from datetime import timedelta
from http import HTTPStatus

from custom_components.lifedomus.const import (
    CONF_ALARM_CODE,
    LD_POLL_INTERVAL_S,
    LdDeviceCategory,
)
from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_load_fixture,
    snapshot_platform,
)
from syrupy.assertion import SnapshotAssertion

from homeassistant.const import STATE_OFF, STATE_ON, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .conftest import ENTRY_DATA, FakeGateway

BATTERY = "binary_sensor.alarm_panel_battery_status"
UNACKNOWLEDGED = "binary_sensor.alarm_panel_unacknowledged_events"
DETECTORS = f"Mobile/GetDevicesFromCatg/{LdDeviceCategory.SURVEILLANCE_DETECTOR}"
FAULTS = "Mobile/GetAlarmFaultObjectList"
HISTORY = "Mobile/GetAlarmHistoryObjectList"


@pytest.fixture
def platforms() -> list[Platform]:
    """Set up the binary sensor platform only."""
    return [Platform.BINARY_SENSOR]


@pytest.mark.usefixtures("entity_registry_enabled_by_default", "init_integration")
async def test_entities(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    snapshot: SnapshotAssertion,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test the binary sensor entities, including the alarm detail items."""
    await snapshot_platform(hass, entity_registry, snapshot, mock_config_entry.entry_id)


@pytest.mark.parametrize(
    "gateway_overrides",
    [
        {
            DETECTORS: (
                "<return><device>"
                "<device_key>DEVC_00000000000000000000000000000000809</device_key>"
                "<device_clsid>CLSID-DEVC-S-DT05</device_clsid>"
                "<room_label>Cellar</room_label><label>Cellar leak</label><states>"
                "<state><state_clsid>CLSID-STATE-VALUE</state_clsid><type>NUMERIC</type>"
                "<values><value><index>0</index><value>1</value></value></values></state>"
                "<state><state_clsid>CLSID-STATE-DT-ALARM</state_clsid>"
                "<type>BOOLEAN</type></state>"
                "<state><state_clsid>CLSID-STATE-LEAK</state_clsid><type>BOOLEAN</type>"
                "<values><value><index>0</index><value>true</value></value></values>"
                "</state></states></device></return>"
            )
        }
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_detector_without_triggered_state(hass: HomeAssistant) -> None:
    """Test that a detector without triggered state uses its first boolean value."""
    assert hass.states.get("binary_sensor.cellar_cellar_leak").state == STATE_ON


@pytest.mark.usefixtures("init_integration")
async def test_unknown_fault_label(caplog: pytest.LogCaptureFixture) -> None:
    """Test that unknown fault labels of the requested category are reported."""
    assert any(
        "{CLSID-LBL-XXD-FAULTS-UNEXPECTED}" in record.getMessage()
        for record in caplog.get_records("setup")
    )


@pytest.mark.usefixtures("init_integration")
async def test_warning_cleared(
    hass: HomeAssistant, gateway: FakeGateway, freezer: FrozenDateTimeFactory
) -> None:
    """Test that the detail items are dropped once the warning clears."""
    gateway.set(
        f"Mobile/GetDevicesFromCatg/{LdDeviceCategory.SURVEILLANCE_PROTECTION}",
        (await async_load_fixture(hass, "devices_alarm.xml")).replace(
            "<state_clsid>CLSID-STATE-ALARM-WARN-BATTERY</state_clsid><type>BOOLEAN</type><values><value><index>0</index><value>true</value>",
            "<state_clsid>CLSID-STATE-ALARM-WARN-BATTERY</state_clsid><type>BOOLEAN</type><values><value><index>0</index><value>false</value>",
        ),
    )

    freezer.tick(timedelta(seconds=LD_POLL_INTERVAL_S))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    state = hass.states.get(BATTERY)
    assert state.state == STATE_OFF
    assert "items" not in state.attributes


async def test_details_unavailable(
    hass: HomeAssistant, gateway: FakeGateway, mock_config_entry: MockConfigEntry
) -> None:
    """Test active warnings whose details cannot be fetched."""
    gateway.load_devices()
    gateway.set(FAULTS, HTTPStatus.SERVICE_UNAVAILABLE)
    gateway.set(HISTORY, HTTPStatus.SERVICE_UNAVAILABLE)
    mock_config_entry.add_to_hass(hass)

    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    assert hass.states.get(BATTERY).attributes["items"] == []
    assert hass.states.get(UNACKNOWLEDGED).attributes["items"] == []


async def test_details_without_alarm_code(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """Test that details are not requested without the alarm access code."""
    gateway.load_devices()
    entry = MockConfigEntry(domain="lifedomus", data=ENTRY_DATA | {CONF_ALARM_CODE: ""})
    entry.add_to_hass(hass)

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert hass.states.get(BATTERY).state == STATE_ON
    assert hass.states.get(BATTERY).attributes["items"] == []
    assert not gateway.requests(FAULTS)
    assert not gateway.requests(HISTORY)
