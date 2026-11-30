"""Tests for the Lifedomus integration setup."""

from http import HTTPStatus
from unittest.mock import AsyncMock

from aiohttp import ClientError
from custom_components.lifedomus.const import (
    CONF_NAME,
    DISCOVERY_INTERVAL,
    DOMAIN,
    LD_PORT,
    MANUFACTURER,
    MODEL,
)
from custom_components.lifedomus.discovery import LifedomusDiscoveredDevice
from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant.typing import WebSocketGenerator

from homeassistant.config_entries import (
    SOURCE_INTEGRATION_DISCOVERY,
    SOURCE_REAUTH,
    ConfigEntryState,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.setup import async_setup_component

from .conftest import ENTRY_DATA, HOST, UUID, VERSION, FakeGateway


async def test_setup_and_unload(
    hass: HomeAssistant,
    gateway: FakeGateway,
    mock_config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
) -> None:
    """Test the setup of an entry, its hub device and its unload."""
    mock_config_entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert mock_config_entry.state is ConfigEntryState.LOADED

    hub = device_registry.async_get_device_by_identifier(
        (DOMAIN, UUID), mock_config_entry.entry_id
    )
    assert hub is not None
    assert hub.manufacturer == MANUFACTURER
    assert hub.model == MODEL
    assert hub.sw_version == VERSION
    assert hub.configuration_url == f"https://{HOST}:{LD_PORT}/"

    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert mock_config_entry.state is ConfigEntryState.NOT_LOADED


@pytest.mark.parametrize(
    ("key", "response"),
    [
        ("Account/GetUUID", ClientError()),
        ("Account/GetUUID", ""),
        ("Account/GetUUID", b"not xml"),
        ("Account/GetUUID", b"<html/>"),
        ("User/Login", HTTPStatus.SERVICE_UNAVAILABLE),
    ],
)
async def test_setup_gateway_unavailable(
    hass: HomeAssistant,
    gateway: FakeGateway,
    mock_config_entry: MockConfigEntry,
    key: str,
    response: Exception | HTTPStatus,
) -> None:
    """Test that the setup is retried while the gateway is unreachable."""
    gateway.set(key, response)
    mock_config_entry.add_to_hass(hass)

    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    assert mock_config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_setup_authentication_failed(
    hass: HomeAssistant, gateway: FakeGateway, mock_config_entry: MockConfigEntry
) -> None:
    """Test that a rejected password starts a reauthentication flow."""
    gateway.set("User/Login", "")
    mock_config_entry.add_to_hass(hass)

    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    assert mock_config_entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == [SOURCE_REAUTH]


@pytest.mark.parametrize("response", [HTTPStatus.INTERNAL_SERVER_ERROR, ""])
async def test_setup_unknown_version_and_title(
    hass: HomeAssistant,
    gateway: FakeGateway,
    device_registry: dr.DeviceRegistry,
    response: HTTPStatus | str,
) -> None:
    """Test the setup when the version is unavailable and the site was renamed."""
    gateway.set("CoreServices/GetVersion", response)
    entry = MockConfigEntry(
        domain=DOMAIN, title="Old name", data=ENTRY_DATA | {CONF_NAME: "New name"}
    )
    entry.add_to_hass(hass)

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.title == "New name"
    hub = device_registry.async_get_device_by_identifier((DOMAIN, UUID), entry.entry_id)
    assert hub is not None
    assert hub.sw_version == "Unknown"


async def test_remove_config_entry_device(
    hass: HomeAssistant,
    gateway: FakeGateway,
    mock_config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
    hass_ws_client: WebSocketGenerator,
) -> None:
    """Test that only devices the gateway no longer reports can be removed."""
    assert await async_setup_component(hass, "config", {})
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    hub = device_registry.async_get_device_by_identifier(
        (DOMAIN, UUID), mock_config_entry.entry_id
    )
    assert hub is not None
    stale = device_registry.async_get_or_create(
        config_entry_id=mock_config_entry.entry_id,
        identifiers={(DOMAIN, "DEVC_00000000000000000000000000000000999")},
    )
    client = await hass_ws_client(hass)

    response = await client.remove_device(hub.id)
    assert not response["success"]

    response = await client.remove_device(stale.id)
    assert response["success"]
    assert device_registry.async_get(stale.id) is None


async def test_background_discovery(
    hass: HomeAssistant,
    gateway: FakeGateway,
    mock_background_discovery: AsyncMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test that gateways found by the periodic probe are offered for setup."""
    mock_background_discovery.return_value = [
        LifedomusDiscoveredDevice("Maison", HOST, UUID)
    ]

    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()

    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [(flow["context"]["source"], flow["step_id"]) for flow in flows] == [
        (SOURCE_INTEGRATION_DISCOVERY, "discovery_confirm")
    ]
    assert mock_background_discovery.await_count == 1

    freezer.tick(DISCOVERY_INTERVAL)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert mock_background_discovery.await_count == 2
    assert len(hass.config_entries.flow.async_progress_by_handler(DOMAIN)) == 1
