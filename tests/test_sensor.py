"""Tests for the Lifedomus sensors."""

from datetime import timedelta
from http import HTTPStatus

from aiohttp import ClientError
from custom_components.lifedomus.const import LD_POLL_INTERVAL_S, LdDeviceCategory
from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_load_fixture,
    snapshot_platform,
)
from syrupy.assertion import SnapshotAssertion

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .conftest import FakeGateway

UPTIME = "sensor.lifedomus_uptime"
UPTIME_KEY = "CLSID-SYSTEM-NB-OF-MIN-SINCE-START-UP"
OPERATING_MODE = "sensor.alarm_panel_operating_mode"
TIME = "sensor.lifedomus_time"
TIME_KEY = "CLSID-SYSTEM-TIME"
ENERGY = "sensor.energy_manager"
REFUSED = HTTPStatus.SERVICE_UNAVAILABLE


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


async def _async_poll(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """Advance the time to the next poll of the coordinators."""
    freezer.tick(timedelta(seconds=LD_POLL_INTERVAL_S))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


@pytest.mark.usefixtures("init_integration")
async def test_system_variable_poll(
    hass: HomeAssistant, gateway: FakeGateway, freezer: FrozenDateTimeFactory
) -> None:
    """Test that the variables with an enabled entity, and only them, are polled."""
    reads = len(gateway.requests("State/GetNewValue"))
    gateway.set(
        f"State/GetNewValue/{UPTIME_KEY}",
        "<return><type>NUMERIC</type><value>12400</value></return>",
    )

    await _async_poll(hass, freezer)

    assert hass.states.get(UPTIME).state == "12400"
    assert [UPTIME_KEY in read for read in gateway.requests("State/GetNewValue")][
        reads:
    ] == [True]


@pytest.mark.parametrize(
    ("variable", "entity_id", "last_state", "state", "response"),
    [
        pytest.param(
            UPTIME_KEY,
            UPTIME,
            "12345",
            STATE_UNAVAILABLE,
            HTTPStatus.SERVICE_UNAVAILABLE,
            id="error",
        ),
        pytest.param(UPTIME_KEY, UPTIME, "12345", STATE_UNKNOWN, "", id="empty"),
        pytest.param(
            UPTIME_KEY,
            UPTIME,
            "12345",
            STATE_UNKNOWN,
            "<return><type>BOOLEAN</type><value>true</value></return>",
            id="other type",
        ),
        pytest.param(
            TIME_KEY,
            TIME,
            "14:05+01:00",
            STATE_UNKNOWN,
            "<return><type>TIME</type></return>",
            id="no value",
        ),
        pytest.param(
            TIME_KEY,
            TIME,
            "14:05+01:00",
            STATE_UNKNOWN,
            "<return><type>TIME</type><value><hour>xx</hour><minute>5</minute></value></return>",
            id="invalid value",
        ),
    ],
)
@pytest.mark.usefixtures("entity_registry_enabled_by_default", "init_integration")
async def test_system_variable_invalid_value(
    hass: HomeAssistant,
    gateway: FakeGateway,
    freezer: FrozenDateTimeFactory,
    variable: str,
    entity_id: str,
    last_state: str,
    state: str,
    response: HTTPStatus | str,
) -> None:
    """Test that a value that cannot be read replaces the last one, until the next poll."""
    endpoint = f"State/GetNewValue/{variable}"
    valid_response = gateway.responses[endpoint]
    gateway.set(endpoint, response)
    await _async_poll(hass, freezer)
    assert hass.states.get(entity_id).state == state

    gateway.set(endpoint, valid_response)
    await _async_poll(hass, freezer)
    assert hass.states.get(entity_id).state == last_state


@pytest.mark.usefixtures("entity_registry_enabled_by_default", "init_integration")
async def test_system_variable_refused(
    hass: HomeAssistant,
    gateway: FakeGateway,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test that refused variables leave the others available, and are logged once per outage."""
    endpoint = f"State/GetNewValue/{UPTIME_KEY}"
    valid_response = gateway.responses[endpoint]
    gateway.set("State/GetNewValue/CLSID-SYSTEM-DATE", HTTPStatus.SERVICE_UNAVAILABLE)
    gateway.set(endpoint, HTTPStatus.SERVICE_UNAVAILABLE)

    await _async_poll(hass, freezer)
    await _async_poll(hass, freezer)

    assert hass.states.get(UPTIME).state == STATE_UNAVAILABLE
    assert hass.states.get(TIME).state == "14:05+01:00"
    assert caplog.text.count(f"Failed to fetch system variable {UPTIME_KEY}") == 1

    gateway.set(endpoint, valid_response)
    await _async_poll(hass, freezer)
    gateway.set(endpoint, HTTPStatus.SERVICE_UNAVAILABLE)
    await _async_poll(hass, freezer)

    assert caplog.text.count(f"Failed to fetch system variable {UPTIME_KEY}") == 2


@pytest.mark.usefixtures("entity_registry_enabled_by_default", "init_integration")
async def test_system_variables_gateway_unreachable(
    hass: HomeAssistant, gateway: FakeGateway, freezer: FrozenDateTimeFactory
) -> None:
    """Test that an unreachable gateway ends the poll at its first request, without any value."""
    reads = len(gateway.requests("State/GetNewValue"))
    gateway.set("State/GetNewValue/CLSID-SYSTEM-DATE", ClientError())

    await _async_poll(hass, freezer)

    assert hass.states.get(UPTIME).state == STATE_UNAVAILABLE
    assert hass.states.get(TIME).state == STATE_UNAVAILABLE
    assert len(gateway.requests("State/GetNewValue")) == reads + 1


@pytest.mark.usefixtures("entity_registry_enabled_by_default", "init_integration")
async def test_system_variable_unanswered(
    hass: HomeAssistant, gateway: FakeGateway, freezer: FrozenDateTimeFactory
) -> None:
    """Test that a variable left unanswered leaves the others available."""
    gateway.set("State/GetNewValue/CLSID-SYSTEM-DATE", TimeoutError())

    await _async_poll(hass, freezer)

    assert hass.states.get("sensor.lifedomus_date").state == STATE_UNAVAILABLE
    assert hass.states.get(UPTIME).state == "12345"
    assert hass.states.get(TIME).state == "14:05+01:00"


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_system_variables_silent_gateway(
    hass: HomeAssistant, gateway: FakeGateway, mock_config_entry: MockConfigEntry
) -> None:
    """Test that a gateway answering no variable delays the setup by two requests only."""
    gateway.load_devices()
    gateway.responses = {
        key: TimeoutError() if key.startswith("State/GetNewValue") else response
        for key, response in gateway.responses.items()
    }
    mock_config_entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    assert hass.states.get(UPTIME).state == STATE_UNAVAILABLE
    assert len(gateway.requests("State/GetNewValue")) == 2


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(HTTPStatus.SERVICE_UNAVAILABLE, id="refused"),
        pytest.param(ClientError(), id="unreachable"),
    ],
)
async def test_system_variable_refresh_failed(
    hass: HomeAssistant,
    gateway: FakeGateway,
    init_integration: MockConfigEntry,
    response: HTTPStatus | Exception,
) -> None:
    """Test that a variable that cannot be read on its own keeps its value."""
    gateway.set(f"State/GetNewValue/{UPTIME_KEY}", response)

    await init_integration.runtime_data.system_variables.async_refresh_variable(
        UPTIME_KEY
    )

    assert hass.states.get(UPTIME).state == "12345"


@pytest.mark.parametrize(
    ("held", "response", "state"),
    [
        pytest.param(
            "CLSID-SYSTEM-YEAR", REFUSED, "12400", id="read after the failure"
        ),
        pytest.param(UPTIME_KEY, REFUSED, "12400", id="read before the failure"),
        pytest.param(
            "CLSID-SYSTEM-DATE",
            REFUSED,
            STATE_UNAVAILABLE,
            id="read before the request",
        ),
        pytest.param(
            "CLSID-SYSTEM-DATE",
            "<return><type>NUMERIC</type><value>12401</value></return>",
            "12401",
            id="read before the value",
        ),
    ],
)
@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_system_variable_read_during_poll(
    hass: HomeAssistant,
    gateway: FakeGateway,
    init_integration: MockConfigEntry,
    held: str,
    response: HTTPStatus | str,
    state: str,
) -> None:
    """Test that the last request of a variable wins, be it the one of the running poll."""
    variables = init_integration.runtime_data.system_variables
    endpoint = f"State/GetNewValue/{UPTIME_KEY}"
    gateway.set(endpoint, response)
    gate = gateway.hold(f"State/GetNewValue/{held}")
    poll = hass.async_create_task(variables.async_refresh())
    await gate.reached.wait()
    gateway.gates.clear()
    gateway.set(endpoint, "<return><type>NUMERIC</type><value>12400</value></return>")
    await variables.async_refresh_variable(UPTIME_KEY)
    gateway.set(endpoint, response)

    gate.set()
    await poll

    assert hass.states.get(UPTIME).state == state


@pytest.mark.parametrize(
    "gateway_overrides",
    [
        pytest.param(
            {f"State/GetNewValue/{UPTIME_KEY}": ClientError()}, id="unreachable"
        )
    ],
)
async def test_system_variable_refresh_after_failed_poll(
    hass: HomeAssistant, gateway: FakeGateway, init_integration: MockConfigEntry
) -> None:
    """Test that a variable read on its own makes the variables available again."""
    assert hass.states.get(UPTIME).state == STATE_UNAVAILABLE
    gateway.set(
        f"State/GetNewValue/{UPTIME_KEY}",
        "<return><type>NUMERIC</type><value>3</value></return>",
    )

    await init_integration.runtime_data.system_variables.async_refresh_variable(
        UPTIME_KEY
    )

    assert hass.states.get(UPTIME).state == "3"


@pytest.mark.parametrize(
    "gateway_overrides",
    [
        pytest.param(
            {f"State/GetNewValue/{UPTIME_KEY}": HTTPStatus.SERVICE_UNAVAILABLE},
            id="refused",
        ),
        pytest.param(
            {f"State/GetNewValue/{UPTIME_KEY}": ClientError()}, id="unreachable"
        ),
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_system_variable_first_read_failed(
    hass: HomeAssistant, gateway: FakeGateway, freezer: FrozenDateTimeFactory
) -> None:
    """Test that a variable that cannot be read at first is read by the next poll."""
    assert hass.states.get(UPTIME).state == STATE_UNAVAILABLE

    gateway.set(
        f"State/GetNewValue/{UPTIME_KEY}",
        "<return><type>NUMERIC</type><value>3</value></return>",
    )
    await _async_poll(hass, freezer)

    assert hass.states.get(UPTIME).state == "3"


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
