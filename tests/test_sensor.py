"""Tests for the Lifedomus sensors."""

from datetime import timedelta
from http import HTTPStatus

from custom_components.lifedomus.const import LD_POLL_INTERVAL_S, LdDeviceCategory
from custom_components.lifedomus.helpers import system_variable_signal
from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_load_fixture,
    snapshot_platform,
)
from syrupy.assertion import SnapshotAssertion

from homeassistant.const import STATE_UNKNOWN, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .conftest import FakeGateway

UPTIME = "sensor.lifedomus_uptime"
UPTIME_KEY = "CLSID-SYSTEM-NB-OF-MIN-SINCE-START-UP"
OPERATING_MODE = "sensor.alarm_panel_operating_mode"
TIME = "sensor.lifedomus_time"
TIME_KEY = "CLSID-SYSTEM-TIME"
ENERGY = "sensor.energy_manager"


@pytest.fixture
def platforms() -> list[Platform]:
    """Set up the sensor platform only."""
    return [Platform.SENSOR]


@pytest.fixture(autouse=True)
def frozen_time(freezer: FrozenDateTimeFactory) -> None:
    """Freeze the time, which dates the sun times reported by the gateway."""
    freezer.move_to("2026-11-29 12:00:00+00:00")


@pytest.mark.usefixtures("entity_registry_enabled_by_default", "init_integration")
async def test_entities(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    snapshot: SnapshotAssertion,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test the sensor entities and their states."""
    await snapshot_platform(hass, entity_registry, snapshot, mock_config_entry.entry_id)


@pytest.mark.usefixtures("init_integration")
async def test_system_variable_push(
    hass: HomeAssistant, gateway: FakeGateway, mock_config_entry: MockConfigEntry
) -> None:
    """Test that a change notification refreshes only the targeted variable."""
    gateway.set(
        f"State/GetNewValue/{UPTIME_KEY}",
        "<return><type>NUMERIC</type><value>12400</value></return>",
    )

    async_dispatcher_send(
        hass, system_variable_signal(mock_config_entry.entry_id), "CLSID-SYSTEM-WEB"
    )
    await hass.async_block_till_done()
    assert hass.states.get(UPTIME).state == "12345"

    async_dispatcher_send(
        hass, system_variable_signal(mock_config_entry.entry_id), UPTIME_KEY
    )
    await hass.async_block_till_done()
    assert hass.states.get(UPTIME).state == "12400"


@pytest.mark.parametrize(
    ("variable", "entity_id", "state", "response"),
    [
        (UPTIME_KEY, UPTIME, "12345", HTTPStatus.SERVICE_UNAVAILABLE),
        (UPTIME_KEY, UPTIME, "12345", ""),
        (
            UPTIME_KEY,
            UPTIME,
            "12345",
            "<return><type>BOOLEAN</type><value>true</value></return>",
        ),
        (TIME_KEY, TIME, "14:05+01:00", "<return><type>TIME</type></return>"),
        (
            TIME_KEY,
            TIME,
            "14:05+01:00",
            "<return><type>TIME</type><value><hour>xx</hour><minute>5</minute></value></return>",
        ),
    ],
)
@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_system_variable_invalid_value(
    hass: HomeAssistant,
    gateway: FakeGateway,
    init_integration: MockConfigEntry,
    variable: str,
    entity_id: str,
    state: str,
    response: HTTPStatus | str,
) -> None:
    """Test that a failed, empty, mistyped or incomplete value keeps the last value."""
    gateway.set(f"State/GetNewValue/{variable}", response)

    async_dispatcher_send(
        hass, system_variable_signal(init_integration.entry_id), variable
    )
    await hass.async_block_till_done()

    assert hass.states.get(entity_id).state == state


@pytest.mark.parametrize(
    "response",
    [
        "",
        "<return><value>n/a</value>"
        "<date><dayInMonth>31</dayInMonth><month>FEBRUARY</month><year>2026</year></date>"
        "<date_reset><dayInMonth>9</dayInMonth><month>SMARCH</month><year>2022</year>"
        "</date_reset></return>",
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_energy_totals_unavailable(
    hass: HomeAssistant,
    gateway: FakeGateway,
    freezer: FrozenDateTimeFactory,
    response: str,
) -> None:
    """Test the energy meter when its totals are missing or invalid."""
    gateway.set("Mobile/GetTotalDataValue", response)

    freezer.tick(timedelta(seconds=LD_POLL_INTERVAL_S))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    state = hass.states.get(ENERGY)
    assert state.state == STATE_UNKNOWN
    assert [state.attributes[key] for key in ("value_reset", "date", "date_reset")] == [
        None,
        None,
        None,
    ]


@pytest.mark.usefixtures("init_integration")
async def test_unknown_operating_mode(
    hass: HomeAssistant, gateway: FakeGateway, freezer: FrozenDateTimeFactory
) -> None:
    """Test that an operating mode outside the known modes is reported as unknown."""
    gateway.set(
        f"Mobile/GetDevicesFromCatg/{LdDeviceCategory.SURVEILLANCE_PROTECTION}",
        (await async_load_fixture(hass, "devices_alarm.xml")).replace(
            "<value>STOP</value>", "<value>NIGHT_MODE</value>"
        ),
    )

    freezer.tick(timedelta(seconds=LD_POLL_INTERVAL_S))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert hass.states.get(OPERATING_MODE).state == STATE_UNKNOWN
