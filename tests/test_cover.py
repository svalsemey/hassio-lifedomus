"""Tests for the Lifedomus covers."""

import pytest
from pytest_homeassistant.common import MockConfigEntry, snapshot_platform
from syrupy.assertion import SnapshotAssertion

from homeassistant.components.cover import (
    ATTR_CURRENT_POSITION,
    ATTR_POSITION,
    DOMAIN as COVER_DOMAIN,
    CoverState,
)
from homeassistant.const import (
    ATTR_ENTITY_ID,
    SERVICE_CLOSE_COVER,
    SERVICE_OPEN_COVER,
    SERVICE_SET_COVER_POSITION,
    SERVICE_STOP_COVER,
    Platform,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .conftest import FakeGateway

COVER = "cover.kitchen_kitchen"
COVER_KEY = "DEVC_00000000000000000000000000000000301"


@pytest.fixture
def platforms() -> list[Platform]:
    """Set up the cover platform only."""
    return [Platform.COVER]


@pytest.mark.usefixtures("init_integration")
async def test_entities(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    snapshot: SnapshotAssertion,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test the cover entities and their states."""
    await snapshot_platform(hass, entity_registry, snapshot, mock_config_entry.entry_id)


@pytest.mark.usefixtures("init_integration")
async def test_cover_actions(hass: HomeAssistant, gateway: FakeGateway) -> None:
    """Test the motor actions, with the position scale inverted for the gateway."""
    await hass.services.async_call(
        COVER_DOMAIN,
        SERVICE_SET_COVER_POSITION,
        {ATTR_ENTITY_ID: COVER, ATTR_POSITION: 25},
        blocking=True,
    )
    assert hass.states.get(COVER).attributes[ATTR_CURRENT_POSITION] == 25

    await hass.services.async_call(
        COVER_DOMAIN, SERVICE_CLOSE_COVER, {ATTR_ENTITY_ID: COVER}, blocking=True
    )
    assert hass.states.get(COVER).state == CoverState.CLOSED

    await hass.services.async_call(
        COVER_DOMAIN, SERVICE_OPEN_COVER, {ATTR_ENTITY_ID: COVER}, blocking=True
    )
    await hass.services.async_call(
        COVER_DOMAIN, SERVICE_STOP_COVER, {ATTR_ENTITY_ID: COVER}, blocking=True
    )

    assert hass.states.get(COVER).state == CoverState.OPEN
    assert gateway.actions() == [
        (
            COVER_KEY,
            "CLSID-DEVC-PROP-MOTOR-VA-POS",
            "CLSID-ACTION-VALUE",
            "<args><arg><name>position</name><value>75</value></arg></args>",
        ),
        (COVER_KEY, "CLSID-DEVC-PROP-MOTOR-UD", "CLSID-ACTION-DOWN", None),
        (COVER_KEY, "CLSID-DEVC-PROP-MOTOR-UD", "CLSID-ACTION-UP", None),
        (COVER_KEY, "CLSID-DEVC-PROP-MOTOR-SW-STOP", "CLSID-ACTION-STOP", None),
    ]
