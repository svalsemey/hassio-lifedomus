"""Tests for the Lifedomus device coordinators."""

import asyncio
from datetime import timedelta
from functools import partial
from http import HTTPStatus

from aiohttp import ClientPayloadError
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
    async_load_fixture,
)

from homeassistant.components.light import DOMAIN as LIGHT_DOMAIN
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import (
    ATTR_ENTITY_ID,
    EVENT_STATE_CHANGED,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    Platform,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir

from .conftest import (
    CERTIFICATE,
    NEW_CERTIFICATE,
    BrokenBody,
    FakeGateway,
    FakeTLS,
    GatewayResponse,
)

LISTING = "Mobile/GetDevicesFromCatg"
LIGHTS = f"{LISTING}/{LdDeviceCategory.ACTUATOR_LIGHT}"
COVERS = f"{LISTING}/{LdDeviceCategory.ACTUATOR_MOTOR}"
LIGHT = "light.laundry_laundry"
OTHER_LIGHT = "light.garden_garden_socket"
LIGHT_KEY = "DEVC_00000000000000000000000000000000401"
OTHER_LIGHT_KEY = "DEVC_00000000000000000000000000000000402"
STATE = "Mobile/GetDeviceState"
ACTION = "CoreServices/ExecuteOneAction"
OTHER_SESSION_KEY = "0th3rs3ss10nk3y00000000000000000000000ab"


@pytest.fixture
def platforms() -> list[Platform]:
    """Set up the light platform only."""
    return [Platform.LIGHT]


async def _async_poll(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """Advance the time to the next poll of the coordinators."""
    freezer.tick(timedelta(seconds=LD_POLL_INTERVAL_S))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


@pytest.mark.usefixtures("init_integration")
async def test_new_device(
    hass: HomeAssistant, gateway: FakeGateway, freezer: FrozenDateTimeFactory
) -> None:
    """Test that a device reported by a later poll gets its entities."""
    new_light = (
        (await async_load_fixture(hass, "devices_light.xml"))
        .split("<device>")[1]
        .split("</device>")[0]
    )
    gateway.set(
        LIGHTS,
        (await async_load_fixture(hass, "devices_light.xml")).replace(
            "</return>",
            "<device>"
            + new_light.replace("0401", "0499").replace("Laundry", "Cellar")
            + "</device></return>",
        ),
    )

    await _async_poll(hass, freezer)

    assert hass.states.get("light.cellar_cellar").state == STATE_OFF


@pytest.mark.usefixtures("init_integration")
async def test_update_failed(
    hass: HomeAssistant, gateway: FakeGateway, freezer: FrozenDateTimeFactory
) -> None:
    """Test that the entities are unavailable while the gateway cannot be polled."""
    gateway.set(LIGHTS, HTTPStatus.SERVICE_UNAVAILABLE)
    await _async_poll(hass, freezer)
    assert hass.states.get(LIGHT).state == STATE_UNAVAILABLE

    gateway.set(LIGHTS, await async_load_fixture(hass, "devices_light.xml"))
    await _async_poll(hass, freezer)
    assert hass.states.get(LIGHT).state == STATE_OFF


async def test_category_unavailable_at_start(
    hass: HomeAssistant,
    gateway: FakeGateway,
    freezer: FrozenDateTimeFactory,
    mock_config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test that a failed category does not keep the others from loading, and comes later."""
    gateway.load_devices()
    gateway.set(LIGHTS, HTTPStatus.SERVICE_UNAVAILABLE)
    mock_config_entry.add_to_hass(hass)

    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert hass.states.get("cover.bedroom_bedroom") is not None
    assert hass.states.get(LIGHT) is None
    assert caplog.text.count("starts without its devices") == 1
    assert "Lifedomus light coordinator starts without its devices" in caplog.text

    gateway.set(LIGHTS, await async_load_fixture(hass, "devices_light.xml"))
    await _async_poll(hass, freezer)

    assert hass.states.get(LIGHT).state == STATE_OFF


async def test_category_unavailable_without_polling(
    hass: HomeAssistant, gateway: FakeGateway, mock_config_entry: MockConfigEntry
) -> None:
    """Test that the setup is retried for a category that nothing would poll again."""
    gateway.load_devices()
    gateway.set(LIGHTS, HTTPStatus.SERVICE_UNAVAILABLE)
    mock_config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(mock_config_entry, pref_disable_polling=True)

    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    assert mock_config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_no_category_at_start(
    hass: HomeAssistant, gateway: FakeGateway, mock_config_entry: MockConfigEntry
) -> None:
    """Test that the setup is retried when the gateway gives no category."""
    gateway.set(LISTING, HTTPStatus.SERVICE_UNAVAILABLE)
    mock_config_entry.add_to_hass(hass)

    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    assert mock_config_entry.state is ConfigEntryState.SETUP_RETRY


async def _async_light_on(hass: HomeAssistant) -> str:
    """Return the state response of the laundry light switched on."""
    light = (
        (await async_load_fixture(hass, "devices_light.xml"))
        .split("<device>")[1]
        .split("</device>")[0]
        .replace("<value>false</value>", "<value>true</value>")
    )
    return f"<return><device>{light}</device></return>"


async def test_poll_older_than_refresh(
    hass: HomeAssistant, gateway: FakeGateway, init_integration: MockConfigEntry
) -> None:
    """Test that a poll does not undo a change read while it was running."""
    lights = init_integration.runtime_data.light
    gateway.set(STATE, await _async_light_on(hass))
    gate = gateway.hold(LISTING)
    poll = hass.async_create_task(lights.async_refresh())
    await gate.reached.wait()

    await lights.async_refresh_device(LIGHT_KEY)
    assert hass.states.get(LIGHT).state == STATE_ON
    gate.set()
    await poll
    assert hass.states.get(LIGHT).state == STATE_ON

    await lights.async_refresh()
    assert hass.states.get(LIGHT).state == STATE_OFF


async def test_poll_newer_than_refresh(
    hass: HomeAssistant, gateway: FakeGateway, init_integration: MockConfigEntry
) -> None:
    """Test that a refresh begun before a poll does not replace its result."""
    lights = init_integration.runtime_data.light
    gateway.set(STATE, await async_load_fixture(hass, "devices_light.xml"))
    gateway.set(LIGHTS, await _async_light_on(hass))
    state_gate, listing_gate = gateway.hold(STATE), gateway.hold(LISTING)
    refresh = hass.async_create_task(lights.async_refresh_device(LIGHT_KEY))
    await state_gate.reached.wait()
    poll = hass.async_create_task(lights.async_refresh())
    await listing_gate.reached.wait()

    state_gate.set()
    await refresh
    listing_gate.set()
    await poll

    assert hass.states.get(LIGHT).state == STATE_ON


async def test_poll_after_failed_command(
    hass: HomeAssistant, gateway: FakeGateway, init_integration: MockConfigEntry
) -> None:
    """Test that a failed command does not keep the device from being polled."""
    gateway.set(ACTION, HTTPStatus.SERVICE_UNAVAILABLE)
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            LIGHT_DOMAIN, SERVICE_TURN_ON, {ATTR_ENTITY_ID: LIGHT}, blocking=True
        )

    gateway.set(LIGHTS, await _async_light_on(hass))
    await init_integration.runtime_data.light.async_refresh()

    assert hass.states.get(LIGHT).state == STATE_ON


@pytest.mark.parametrize(
    "held",
    [
        pytest.param([LISTING, ACTION], id="poll first"),
        pytest.param([ACTION, LISTING], id="command first"),
    ],
)
async def test_poll_overlapping_command(
    hass: HomeAssistant,
    gateway: FakeGateway,
    init_integration: MockConfigEntry,
    held: list[str],
) -> None:
    """Test that a poll does not undo the command it overlaps."""
    lights = init_integration.runtime_data.light
    operations = {
        LISTING: lights.async_refresh,
        ACTION: partial(
            hass.services.async_call,
            LIGHT_DOMAIN,
            SERVICE_TURN_ON,
            {ATTR_ENTITY_ID: LIGHT},
            blocking=True,
        ),
    }
    gates = {key: gateway.hold(key) for key in held}
    tasks = {}
    for key in held:
        tasks[key] = hass.async_create_task(operations[key]())
        await gates[key].reached.wait()

    gates[LISTING].set()
    await tasks[LISTING]
    assert hass.states.get(LIGHT).state == STATE_ON
    gates[ACTION].set()
    await tasks[ACTION]
    assert hass.states.get(LIGHT).state == STATE_ON

    await lights.async_refresh()
    assert hass.states.get(LIGHT).state == STATE_OFF


async def test_command_during_refresh(
    hass: HomeAssistant, gateway: FakeGateway, init_integration: MockConfigEntry
) -> None:
    """Test that a device is not read until the end of a command begun meanwhile."""
    lights = init_integration.runtime_data.light
    light_on = await _async_light_on(hass)
    gateway.set(STATE, [light_on.replace("<value>true", "<value>false"), light_on])
    state_gate, action_gate = gateway.hold(STATE), gateway.hold(ACTION)
    refresh = hass.async_create_task(lights.async_refresh_device(LIGHT_KEY))
    await state_gate.reached.wait()
    command = hass.async_create_task(
        hass.services.async_call(
            LIGHT_DOMAIN, SERVICE_TURN_ON, {ATTR_ENTITY_ID: LIGHT}, blocking=True
        )
    )
    await action_gate.reached.wait()

    state_gate.set()
    assert not await refresh
    assert hass.states.get(LIGHT).state == STATE_ON

    assert not await lights.async_refresh_device(LIGHT_KEY)
    assert len(gateway.requests(STATE)) == 1

    action_gate.set()
    await command
    assert await lights.async_refresh_device(LIGHT_KEY)

    assert hass.states.get(LIGHT).state == STATE_ON
    assert len(gateway.requests(STATE)) == 2


async def test_command_finished_during_refresh(
    hass: HomeAssistant, gateway: FakeGateway, init_integration: MockConfigEntry
) -> None:
    """Test that a device read before a command, now over, is to be read again."""
    lights = init_integration.runtime_data.light
    light_on = await _async_light_on(hass)
    gateway.set(STATE, [light_on.replace("<value>true", "<value>false"), light_on])
    gate = gateway.hold(STATE)
    changes = async_capture_events(hass, EVENT_STATE_CHANGED)
    refresh = hass.async_create_task(lights.async_refresh_device(LIGHT_KEY))
    await gate.reached.wait()
    await hass.services.async_call(
        LIGHT_DOMAIN, SERVICE_TURN_ON, {ATTR_ENTITY_ID: LIGHT}, blocking=True
    )

    gate.set()
    assert not await refresh
    assert await lights.async_refresh_device(LIGHT_KEY)

    assert [change.data["new_state"].state for change in changes] == [STATE_ON]
    assert len(gateway.requests(STATE)) == 2


async def test_refresh_during_command_on_other_device(
    hass: HomeAssistant, gateway: FakeGateway, init_integration: MockConfigEntry
) -> None:
    """Test that a command on a device does not put off the refresh of another one."""
    lights = init_integration.runtime_data.light
    gateway.set(STATE, await _async_light_on(hass))
    gate = gateway.hold(ACTION)
    command = hass.async_create_task(
        hass.services.async_call(
            LIGHT_DOMAIN,
            SERVICE_TURN_OFF,
            {ATTR_ENTITY_ID: OTHER_LIGHT},
            blocking=True,
        )
    )
    await gate.reached.wait()

    assert await lights.async_refresh_device(LIGHT_KEY)
    assert hass.states.get(LIGHT).state == STATE_ON
    assert hass.states.get(OTHER_LIGHT).state == STATE_OFF

    gate.set()
    await command


async def test_poll_failed_during_command(
    hass: HomeAssistant, gateway: FakeGateway, init_integration: MockConfigEntry
) -> None:
    """Test that a category that fails during a command is polled again at its end."""
    lights = init_integration.runtime_data.light
    gate = gateway.hold(ACTION)
    command = hass.async_create_task(
        hass.services.async_call(
            LIGHT_DOMAIN, SERVICE_TURN_ON, {ATTR_ENTITY_ID: LIGHT}, blocking=True
        )
    )
    await gate.reached.wait()
    gateway.set(LIGHTS, HTTPStatus.SERVICE_UNAVAILABLE)
    await lights.async_refresh()
    gateway.set(LIGHTS, await async_load_fixture(hass, "devices_light.xml"))

    assert not await lights.async_refresh_device(LIGHT_KEY)
    assert hass.states.get(LIGHT).state == STATE_UNAVAILABLE

    gate.set()
    await command
    assert await lights.async_refresh_device(LIGHT_KEY)

    assert hass.states.get(LIGHT).state == STATE_OFF


async def test_command_kept_over_other_device(
    hass: HomeAssistant, gateway: FakeGateway, init_integration: MockConfigEntry
) -> None:
    """Test that the refresh of a device does not undo a command on another one."""
    lights = init_integration.runtime_data.light
    await lights.async_refresh()
    gateway.set(STATE, await async_load_fixture(hass, "devices_light.xml"))
    await hass.services.async_call(
        LIGHT_DOMAIN, SERVICE_TURN_ON, {ATTR_ENTITY_ID: LIGHT}, blocking=True
    )

    await lights.async_refresh_device(OTHER_LIGHT_KEY)

    assert gateway.requests(STATE)
    assert hass.states.get(LIGHT).state == STATE_ON


async def test_refresh_after_failed_poll(
    hass: HomeAssistant, gateway: FakeGateway, init_integration: MockConfigEntry
) -> None:
    """Test that the refresh of a device polls a failed category again."""
    lights = init_integration.runtime_data.light
    gateway.set(LIGHTS, HTTPStatus.SERVICE_UNAVAILABLE)
    gateway.set(STATE, await _async_light_on(hass))
    await lights.async_refresh()

    await lights.async_refresh_device(LIGHT_KEY)

    assert {state.state for state in hass.states.async_all(LIGHT_DOMAIN)} == {
        STATE_UNAVAILABLE
    }

    gateway.set(LIGHTS, await async_load_fixture(hass, "devices_light.xml"))
    await lights.async_refresh_device(OTHER_LIGHT_KEY)

    assert hass.states.get(LIGHT).state == STATE_OFF


async def test_device_removed_by_running_poll(
    hass: HomeAssistant, gateway: FakeGateway, init_integration: MockConfigEntry
) -> None:
    """Test that a poll removes a device, even refreshed while it was running."""
    lights = init_integration.runtime_data.light
    gateway.set(STATE, await _async_light_on(hass))
    gateway.set(LIGHTS, "<return/>")
    gate = gateway.hold(LISTING)
    poll = hass.async_create_task(lights.async_refresh())
    await gate.reached.wait()
    await lights.async_refresh_device(LIGHT_KEY)
    assert hass.states.get(LIGHT).state == STATE_ON

    gate.set()
    await poll

    assert hass.states.get(LIGHT).state == STATE_UNAVAILABLE


async def test_device_removed_while_refreshed(
    hass: HomeAssistant, gateway: FakeGateway, init_integration: MockConfigEntry
) -> None:
    """Test that the refresh of a device does not bring it back."""
    lights = init_integration.runtime_data.light
    gateway.set(STATE, await _async_light_on(hass))
    gate = gateway.hold(STATE)
    refresh = hass.async_create_task(lights.async_refresh_device(LIGHT_KEY))
    await gate.reached.wait()
    gateway.set(LIGHTS, "<return/>")
    await lights.async_refresh()

    gate.set()
    await refresh

    assert hass.states.get(LIGHT).state == STATE_UNAVAILABLE


async def test_identity_changed(
    hass: HomeAssistant,
    tls: FakeTLS,
    freezer: FrozenDateTimeFactory,
    init_integration: MockConfigEntry,
    issue_registry: ir.IssueRegistry,
) -> None:
    """Test the repair issue of a certificate changed while running, until it is back."""
    issue_id = f"identity_changed_{init_integration.entry_id}"
    tls.certificate = NEW_CERTIFICATE

    await _async_poll(hass, freezer)

    assert hass.states.get(LIGHT).state == STATE_UNAVAILABLE
    assert issue_registry.async_get_issue(DOMAIN, issue_id)

    tls.certificate = CERTIFICATE
    await _async_poll(hass, freezer)

    assert hass.states.get(LIGHT).state == STATE_OFF
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None


@pytest.mark.parametrize(
    "refusal",
    [
        pytest.param(HTTPStatus.FORBIDDEN, id="refused"),
        pytest.param(
            BrokenBody(ClientPayloadError(), HTTPStatus.FORBIDDEN), id="unreadable body"
        ),
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_session_renewed(
    hass: HomeAssistant,
    gateway: FakeGateway,
    freezer: FrozenDateTimeFactory,
    refusal: GatewayResponse,
) -> None:
    """Test that an expired session is renewed and the request retried."""
    gateway.set(LIGHTS, [refusal, await async_load_fixture(hass, "devices_light.xml")])

    await _async_poll(hass, freezer)

    assert hass.states.get(LIGHT).state == STATE_OFF
    assert len(gateway.requests("User/Login")) == 2


@pytest.mark.parametrize(
    ("login", "retries", "state"),
    [
        pytest.param(
            f"<return>{OTHER_SESSION_KEY}</return>", 1, STATE_OFF, id="renewed"
        ),
        pytest.param(
            HTTPStatus.SERVICE_UNAVAILABLE, 0, STATE_UNAVAILABLE, id="not renewed"
        ),
    ],
)
async def test_session_renewed_once(
    hass: HomeAssistant,
    gateway: FakeGateway,
    init_integration: MockConfigEntry,
    login: GatewayResponse,
    retries: int,
    state: str,
) -> None:
    """Test that the requests refused together share one renewal and its outcome."""
    coordinators = init_integration.runtime_data.coordinators
    gateway.set(
        LIGHTS,
        [HTTPStatus.FORBIDDEN, await async_load_fixture(hass, "devices_light.xml")],
    )
    gateway.set(
        COVERS,
        [HTTPStatus.FORBIDDEN, await async_load_fixture(hass, "devices_cover.xml")],
    )
    gateway.set("User/Login", login)
    gateway.gates["User/Login"] = asyncio.Event()

    for coordinator in coordinators:
        hass.async_create_task(coordinator.async_refresh())
    assert len(gateway.requests(LISTING)) == 2 * len(coordinators)
    gateway.gates["User/Login"].set()
    await hass.async_block_till_done()

    assert len(gateway.requests("User/Login")) == 2
    assert len(gateway.requests(LISTING)) == 2 * (len(coordinators) + retries)
    assert hass.states.get(LIGHT).state == state


async def test_session_renewed_meanwhile(
    hass: HomeAssistant, gateway: FakeGateway, init_integration: MockConfigEntry
) -> None:
    """Test that a request refused after the renewal is only sent again."""
    runtime = init_integration.runtime_data
    gateway.set(
        LIGHTS,
        [HTTPStatus.FORBIDDEN, await async_load_fixture(hass, "devices_light.xml")],
    )
    gateway.set(
        COVERS,
        [HTTPStatus.FORBIDDEN, await async_load_fixture(hass, "devices_cover.xml")],
    )
    gate = gateway.gates[LISTING] = asyncio.Event()
    refresh = hass.async_create_task(runtime.cover.async_refresh())
    del gateway.gates[LISTING]

    await runtime.light.async_refresh()
    assert len(gateway.requests("User/Login")) == 2
    gate.set()
    await refresh

    assert runtime.cover.last_update_success
    assert len(gateway.requests("User/Login")) == 2


async def test_session_renewal_cancelled(
    hass: HomeAssistant, gateway: FakeGateway, init_integration: MockConfigEntry
) -> None:
    """Test that a waiting request renews the session when the first one is cancelled."""
    runtime = init_integration.runtime_data
    gateway.set("CoreServices/ExecuteOneAction", HTTPStatus.FORBIDDEN)
    gateway.set(
        LIGHTS,
        [HTTPStatus.FORBIDDEN, await async_load_fixture(hass, "devices_light.xml")],
    )
    gateway.gates["User/Login"] = asyncio.Event()
    action = hass.async_create_task(
        runtime.api.async_execute_one_action(
            target_key=LIGHT_KEY, prop_clsid="", action_clsid=""
        )
    )
    refresh = hass.async_create_task(runtime.light.async_refresh())

    action.cancel()
    gateway.gates["User/Login"].set()
    await refresh

    assert action.cancelled()
    assert runtime.light.last_update_success
    assert len(gateway.requests("User/Login")) == 3


@pytest.mark.usefixtures("init_integration")
async def test_session_refused(
    hass: HomeAssistant, gateway: FakeGateway, freezer: FrozenDateTimeFactory
) -> None:
    """Test that a password rejected while polling starts a reauthentication."""
    gateway.set(LIGHTS, HTTPStatus.FORBIDDEN)
    gateway.set("User/Login", "")

    await _async_poll(hass, freezer)

    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == [SOURCE_REAUTH]
