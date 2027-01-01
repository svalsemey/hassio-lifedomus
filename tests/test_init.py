"""Tests for the Lifedomus integration setup."""

from http import HTTPStatus
from unittest.mock import AsyncMock

from aiohttp import ClientError, ClientPayloadError
from custom_components.lifedomus.const import (
    CONF_CERTIFICATE_FINGERPRINT,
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
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from homeassistant.setup import async_setup_component

from .conftest import (
    CERTIFICATE,
    CERTIFICATE_FINGERPRINT,
    ENTRY_DATA,
    HOST,
    UUID,
    VERSION,
    BrokenBody,
    FakeGateway,
    FakeTLS,
    GatewayResponse,
)

LEGACY_ENTRY_DATA = {
    key: value
    for key, value in ENTRY_DATA.items()
    if key != CONF_CERTIFICATE_FINGERPRINT
}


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
        pytest.param("Account/GetUUID", ClientError(), id="unreachable"),
        pytest.param("Account/GetUUID", "", id="no uuid"),
        pytest.param("Account/GetUUID", b"not xml", id="not xml"),
        pytest.param("Account/GetUUID", b"<html/>", id="not soap"),
        pytest.param(
            "Account/GetUUID",
            b'<!DOCTYPE a [<!ENTITY b "c">]><a>&b;</a>',
            id="forbidden xml",
        ),
        pytest.param("Account/GetUUID", b"\xff", id="undecodable body"),
        pytest.param(
            "Account/GetUUID", BrokenBody(ClientPayloadError()), id="interrupted body"
        ),
        pytest.param("Account/GetUUID", BrokenBody(TimeoutError()), id="stalled body"),
        pytest.param("User/Login", HTTPStatus.SERVICE_UNAVAILABLE, id="login error"),
        pytest.param(
            "User/Login", BrokenBody(ClientPayloadError()), id="interrupted login"
        ),
    ],
)
async def test_setup_gateway_unavailable(
    hass: HomeAssistant,
    gateway: FakeGateway,
    mock_config_entry: MockConfigEntry,
    key: str,
    response: GatewayResponse,
) -> None:
    """Test that the setup is retried while the gateway cannot be used."""
    gateway.set(key, response)
    mock_config_entry.add_to_hass(hass)

    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    assert mock_config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_certificate_recorded(
    hass: HomeAssistant, gateway: FakeGateway, tls: FakeTLS
) -> None:
    """Test that an entry without recorded certificate records the presented one."""
    entry = MockConfigEntry(domain=DOMAIN, data=LEGACY_ENTRY_DATA)
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.data[CONF_CERTIFICATE_FINGERPRINT] == CERTIFICATE_FINGERPRINT
    assert tls.connections == [(HOST, LD_PORT)]


@pytest.mark.parametrize(
    ("certificate", "error"),
    [(b"", None), (CERTIFICATE, OSError("Connection refused"))],
)
async def test_certificate_unreadable(
    hass: HomeAssistant,
    gateway: FakeGateway,
    tls: FakeTLS,
    certificate: bytes,
    error: OSError | None,
) -> None:
    """Test that the setup is retried while the certificate cannot be read."""
    tls.certificate = certificate
    tls.error = error
    entry = MockConfigEntry(domain=DOMAIN, data=LEGACY_ENTRY_DATA)
    entry.add_to_hass(hass)

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert CONF_CERTIFICATE_FINGERPRINT not in entry.data


async def test_identity_changed(
    hass: HomeAssistant,
    gateway: FakeGateway,
    tls: FakeTLS,
    mock_config_entry: MockConfigEntry,
    issue_registry: ir.IssueRegistry,
) -> None:
    """Test that another certificate stops the setup before any credential is sent.

    The repair issue is removed by a successful setup and with the entry.
    """
    issue_id = f"identity_changed_{mock_config_entry.entry_id}"
    tls.certificate = b"other certificate"
    mock_config_entry.add_to_hass(hass)

    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    assert mock_config_entry.state is ConfigEntryState.SETUP_ERROR
    assert not gateway.requests("User/Login")
    issue = issue_registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.is_fixable
    assert issue.translation_key == "identity_changed"

    tls.certificate = CERTIFICATE
    assert await hass.config_entries.async_reload(mock_config_entry.entry_id)
    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None

    tls.certificate = b"other certificate"
    await hass.config_entries.async_reload(mock_config_entry.entry_id)
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is not None
    assert await hass.config_entries.async_remove(mock_config_entry.entry_id)
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None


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


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(HTTPStatus.INTERNAL_SERVER_ERROR, id="http error"),
        pytest.param("", id="no version"),
        pytest.param(BrokenBody(TimeoutError()), id="stalled body"),
    ],
)
async def test_setup_unknown_version_and_title(
    hass: HomeAssistant,
    gateway: FakeGateway,
    device_registry: dr.DeviceRegistry,
    response: GatewayResponse,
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
