"""Tests for the Lifedomus buttons."""

from custom_components.lifedomus.const import CONF_ALARM_CODE, DOMAIN, LdDeviceCategory
import pytest
from pytest_homeassistant.common import MockConfigEntry, load_fixture, snapshot_platform
from syrupy.assertion import SnapshotAssertion

from homeassistant.components.button import DOMAIN as BUTTON_DOMAIN, ButtonService
from homeassistant.const import ATTR_ENTITY_ID, STATE_UNAVAILABLE, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from .conftest import ALARM_CODE, ALARM_DEVICE_KEY, ENTRY_DATA, FakeGateway


@pytest.fixture
def platforms() -> list[Platform]:
    """Set up the button platform only."""
    return [Platform.BUTTON]


@pytest.mark.usefixtures("init_integration")
async def test_entities(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    snapshot: SnapshotAssertion,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test the button entities and their states."""
    await snapshot_platform(hass, entity_registry, snapshot, mock_config_entry.entry_id)


@pytest.mark.parametrize(
    "gateway_overrides",
    [
        pytest.param(
            {
                f"Mobile/GetDevicesFromCatg/{LdDeviceCategory.ACTUATOR_REMOTE_CONTROL}": (
                    load_fixture("devices_push_button.xml").replace(
                        "DEVC_00000000000000000000000000000000501", "DEVC_501"
                    )
                )
            },
            id="malformed key",
        )
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_invalid_device_key(hass: HomeAssistant, gateway: FakeGateway) -> None:
    """Test that no request is sent for a device whose key is malformed."""
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            BUTTON_DOMAIN,
            ButtonService.PRESS,
            {ATTR_ENTITY_ID: "button.kitchen_coffee_machine"},
            blocking=True,
        )

    assert err.value.translation_key == "invalid_response"
    assert not gateway.actions()


@pytest.mark.usefixtures("init_integration")
async def test_press(hass: HomeAssistant, gateway: FakeGateway) -> None:
    """Test the push button and the alarm actions sent with the access code."""
    for entity_id in (
        "button.kitchen_coffee_machine",
        "button.alarm_panel_full_arming",
        "button.alarm_panel_stop",
        "button.alarm_panel_acknowledge_events",
    ):
        await hass.services.async_call(
            BUTTON_DOMAIN,
            ButtonService.PRESS,
            {ATTR_ENTITY_ID: entity_id},
            blocking=True,
        )

    password = (
        f"<args><arg><name>password</name><value>{ALARM_CODE}</value></arg></args>"
    )
    assert gateway.actions() == [
        (
            "DEVC_00000000000000000000000000000000501",
            "CLSID-DEVC-PROP-MOTOR-ONOFF",
            "CLSID-ACTION-PUSH",
            None,
        ),
        (
            ALARM_DEVICE_KEY,
            "CLSID-DEVC-PROP-ALARM-OPERATING-MODE",
            "CLSID-ACTION-ALARM-FULL-ARMING",
            password,
        ),
        (
            ALARM_DEVICE_KEY,
            "CLSID-DEVC-PROP-ALARM-OPERATING-MODE",
            "CLSID-ACTION-ALARM-STOP",
            password,
        ),
        (
            ALARM_DEVICE_KEY,
            "CLSID-DEVC-PROP-ALARM-ACKNOWLEDGE-EVENTS",
            "CLSID-ACTION-ALARM-ACKNOWLEDGE-EVENTS",
            password,
        ),
    ]


async def test_alarm_buttons_without_code(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """Test that without stored alarm code, the alarm buttons are unavailable and send nothing."""
    gateway.load_devices()
    entry = MockConfigEntry(domain=DOMAIN, data=ENTRY_DATA | {CONF_ALARM_CODE: ""})
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    for entity_id in (
        "button.alarm_panel_full_arming",
        "button.alarm_panel_stop",
        "button.alarm_panel_acknowledge_events",
    ):
        await hass.services.async_call(
            BUTTON_DOMAIN,
            ButtonService.PRESS,
            {ATTR_ENTITY_ID: entity_id},
            blocking=True,
        )
        assert hass.states.get(entity_id).state == STATE_UNAVAILABLE

    assert hass.states.get("button.kitchen_coffee_machine").state != STATE_UNAVAILABLE
    assert not gateway.actions()
