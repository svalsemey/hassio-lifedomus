"""Tests for the Lifedomus integration setup."""

from http import HTTPStatus
from unittest.mock import AsyncMock, patch

from aiohttp import ClientError, ClientPayloadError
from custom_components.lifedomus.const import (
    CONF_CERTIFICATE_FINGERPRINT,
    CONF_HOST,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_SITE_KEY,
    CONF_UUID,
    DISCOVERY_INTERVAL,
    DOMAIN,
    LD_PORT,
    MANUFACTURER,
    MODEL,
    LdDeviceCategory,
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
from homeassistant.const import Platform
from homeassistant.core import DOMAIN as HOMEASSISTANT_DOMAIN, HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.setup import async_setup_component

from .conftest import (
    CERTIFICATE,
    CERTIFICATE_FINGERPRINT,
    ENTRY_DATA,
    HOST,
    LEGACY_ENTRY_DATA,
    NEW_CERTIFICATE,
    NEW_CERTIFICATE_FINGERPRINT,
    NEW_UUID,
    OTHER_HOST,
    OTHER_SITE_KEY,
    OTHER_USER,
    PASSWORD,
    SITE_KEY,
    SITE_LABEL,
    UUID,
    VERSION,
    BrokenBody,
    FakeGateway,
    FakeTLS,
    GatewayResponse,
)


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


@pytest.mark.parametrize(
    ("data", "certificate", "uuid"),
    [
        pytest.param(ENTRY_DATA, NEW_CERTIFICATE, UUID, id="other certificate"),
        pytest.param(
            LEGACY_ENTRY_DATA, CERTIFICATE, NEW_UUID, id="other uuid on first contact"
        ),
    ],
)
async def test_identity_changed(
    hass: HomeAssistant,
    gateway: FakeGateway,
    tls: FakeTLS,
    issue_registry: ir.IssueRegistry,
    data: dict[str, str],
    certificate: bytes,
    uuid: str,
) -> None:
    """Test that another gateway gets no credential, and that the recorded one is awaited."""
    entry = MockConfigEntry(domain=DOMAIN, data=data)
    entry.add_to_hass(hass)
    issue_id = f"identity_changed_{entry.entry_id}"
    tls.certificate = certificate
    gateway.set("Account/GetUUID", f"<return>{uuid}</return>")

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert entry.data == data
    assert not gateway.requests("User/Login")
    issue = issue_registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.is_fixable
    assert issue.translation_key == "identity_changed"

    tls.certificate = CERTIFICATE
    gateway.set("Account/GetUUID", f"<return>{UUID}</return>")
    assert await hass.config_entries.async_reload(entry.entry_id)

    assert entry.state is ConfigEntryState.LOADED
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None


async def test_recorded_gateway_back_refusing_password(
    hass: HomeAssistant,
    gateway: FakeGateway,
    tls: FakeTLS,
    mock_config_entry: MockConfigEntry,
    issue_registry: ir.IssueRegistry,
) -> None:
    """Test that only the reauthentication is left when the gateway is back."""
    issue_id = f"identity_changed_{mock_config_entry.entry_id}"
    tls.certificate = NEW_CERTIFICATE
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    assert issue_registry.async_get_issue(DOMAIN, issue_id)

    tls.certificate = CERTIFICATE
    gateway.set("User/Login", "")
    await hass.config_entries.async_reload(mock_config_entry.entry_id)

    assert mock_config_entry.state is ConfigEntryState.SETUP_ERROR
    assert not issue_registry.async_get_issue(DOMAIN, issue_id)


@pytest.mark.parametrize("platforms", [[Platform.LIGHT]], ids=["no variable"])
async def test_identity_issue_without_variable(
    hass: HomeAssistant,
    gateway: FakeGateway,
    tls: FakeTLS,
    mock_config_entry: MockConfigEntry,
    platforms: list[Platform],
    issue_registry: ir.IssueRegistry,
) -> None:
    """Test that the issue raised by the last category is not removed by an empty poll."""
    gateway.load_devices()
    # The sensors are polled last, after the push buttons.
    gate = gateway.hold(
        f"Mobile/GetDevicesFromCatg/{LdDeviceCategory.ACTUATOR_REMOTE_CONTROL}"
    )
    mock_config_entry.add_to_hass(hass)
    with patch("custom_components.lifedomus._PLATFORMS", platforms):
        setup = hass.async_create_task(
            hass.config_entries.async_setup(mock_config_entry.entry_id)
        )
        await gate.reached.wait()
        tls.certificate = NEW_CERTIFICATE
        gate.set()
        await setup

    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert issue_registry.async_get_issue(
        DOMAIN, f"identity_changed_{mock_config_entry.entry_id}"
    )


async def test_identity_issue_removed_with_entry(
    hass: HomeAssistant,
    gateway: FakeGateway,
    tls: FakeTLS,
    mock_config_entry: MockConfigEntry,
    issue_registry: ir.IssueRegistry,
) -> None:
    """Test that removing the entry of a changed gateway removes its repair issue."""
    tls.certificate = NEW_CERTIFICATE
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert len(issue_registry.issues) == 1

    await hass.config_entries.async_remove(mock_config_entry.entry_id)

    assert not issue_registry.issues


async def _async_replace_gateway(
    hass: HomeAssistant, gateway: FakeGateway, tls: FakeTLS, entry: MockConfigEntry
) -> None:
    """Reload an entry whose gateway was replaced, its certificate being accepted."""
    tls.certificate = NEW_CERTIFICATE
    gateway.set("Account/GetUUID", f"<return>{NEW_UUID}</return>")
    hass.config_entries.async_update_entry(
        entry,
        data={**entry.data, CONF_CERTIFICATE_FINGERPRINT: NEW_CERTIFICATE_FINGERPRINT},
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()


async def test_gateway_replaced(
    hass: HomeAssistant,
    gateway: FakeGateway,
    tls: FakeTLS,
    init_integration: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
) -> None:
    """Test that the devices and entities of a replaced gateway are kept."""
    entry_id = init_integration.entry_id
    devices = {
        device.id: {
            (domain, key.replace(UUID, NEW_UUID)) for domain, key in device.identifiers
        }
        for device in dr.async_entries_for_config_entry(device_registry, entry_id)
    }
    entities = {
        entity.entity_id: entity.unique_id.replace(UUID, NEW_UUID)
        for entity in er.async_entries_for_config_entry(entity_registry, entry_id)
    }
    assert any(NEW_UUID in unique_id for unique_id in entities.values())

    await _async_replace_gateway(hass, gateway, tls, init_integration)

    assert init_integration.state is ConfigEntryState.LOADED
    assert init_integration.unique_id == f"{NEW_UUID}:{SITE_KEY}"
    assert init_integration.data == ENTRY_DATA | {
        CONF_UUID: NEW_UUID,
        CONF_CERTIFICATE_FINGERPRINT: NEW_CERTIFICATE_FINGERPRINT,
    }
    assert {
        device.id: device.identifiers
        for device in dr.async_entries_for_config_entry(device_registry, entry_id)
    } == devices
    assert {
        entity.entity_id: entity.unique_id
        for entity in er.async_entries_for_config_entry(entity_registry, entry_id)
    } == entities


async def test_gateway_replaced_with_two_sites(
    hass: HomeAssistant,
    gateway: FakeGateway,
    tls: FakeTLS,
    init_integration: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    """Test that the entries of two sites keep the system variables they share."""
    other_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"{UUID}:{OTHER_SITE_KEY}",
        data=ENTRY_DATA | {CONF_SITE_KEY: OTHER_SITE_KEY},
    )
    other_entry.add_to_hass(hass)
    shared = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"{UUID}::system::CLSID-SYSTEM-DATE"
    )
    assert shared is not None
    entity_registry.async_update_entity(shared, config_entry_id=other_entry.entry_id)
    entity_ids = {
        entity.entity_id: entity.unique_id.replace(UUID, NEW_UUID)
        for entity in entity_registry.entities.values()
    }

    await _async_replace_gateway(hass, gateway, tls, init_integration)
    await _async_replace_gateway(hass, gateway, tls, other_entry)

    assert init_integration.state is ConfigEntryState.LOADED
    assert other_entry.state is ConfigEntryState.LOADED
    assert other_entry.unique_id == f"{NEW_UUID}:{OTHER_SITE_KEY}"
    assert {
        entity.entity_id: entity.unique_id
        for entity in entity_registry.entities.values()
    } == entity_ids


async def test_gateway_replaced_variable_in_use(
    hass: HomeAssistant,
    gateway: FakeGateway,
    tls: FakeTLS,
    init_integration: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    """Test that a system variable already known on the new gateway is not renamed."""
    created = entity_registry.async_get_or_create(
        "sensor", DOMAIN, f"{NEW_UUID}::system::CLSID-SYSTEM-DATE"
    )

    await _async_replace_gateway(hass, gateway, tls, init_integration)

    assert init_integration.state is ConfigEntryState.LOADED
    unique_ids = [entity.unique_id for entity in entity_registry.entities.values()]
    assert unique_ids.count(created.unique_id) == 1
    assert [unique_id for unique_id in unique_ids if UUID in unique_id] == [
        f"{UUID}::system::CLSID-SYSTEM-DATE"
    ]


async def test_gateway_replaced_before_first_setup(
    hass: HomeAssistant, gateway: FakeGateway, mock_config_entry: MockConfigEntry
) -> None:
    """Test that an entry without hub device yet follows the new gateway."""
    gateway.set("Account/GetUUID", f"<return>{NEW_UUID}</return>")
    mock_config_entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    assert mock_config_entry.data[CONF_UUID] == NEW_UUID


async def test_gateway_replaced_discovered(
    hass: HomeAssistant,
    gateway: FakeGateway,
    tls: FakeTLS,
    init_integration: MockConfigEntry,
) -> None:
    """Test that the new gateway is no longer offered for setup once followed."""
    gateway.set("Account/GetUUID", f"<return>{NEW_UUID}</return>")
    await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_INTEGRATION_DISCOVERY},
        data={CONF_HOST: OTHER_HOST, CONF_NAME: "Maison"},
    )
    assert len(hass.config_entries.flow.async_progress_by_handler(DOMAIN)) == 1

    await _async_replace_gateway(hass, gateway, tls, init_integration)

    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)


async def test_gateway_replaced_before(
    hass: HomeAssistant,
    gateway: FakeGateway,
    tls: FakeTLS,
    init_integration: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
) -> None:
    """Test that the hub devices are kept when the new gateway already has one."""
    hubs = [
        device_registry.async_get_or_create(
            config_entry_id=init_integration.entry_id, identifiers={(DOMAIN, uuid)}
        )
        for uuid in (UUID, NEW_UUID)
    ]

    await _async_replace_gateway(hass, gateway, tls, init_integration)

    assert init_integration.state is ConfigEntryState.LOADED
    assert init_integration.data[CONF_UUID] == NEW_UUID
    assert [
        device_registry.async_get_device_by_identifier(
            (DOMAIN, uuid), init_integration.entry_id
        ).id
        for uuid in (UUID, NEW_UUID)
    ] == [hub.id for hub in hubs]


async def test_gateway_replaced_site_in_use(
    hass: HomeAssistant,
    gateway: FakeGateway,
    tls: FakeTLS,
    init_integration: MockConfigEntry,
) -> None:
    """Test that an entry does not take over a site held by another entry."""
    MockConfigEntry(domain=DOMAIN, unique_id=f"{NEW_UUID}:{SITE_KEY}").add_to_hass(hass)

    await _async_replace_gateway(hass, gateway, tls, init_integration)

    assert init_integration.state is ConfigEntryState.LOADED
    assert init_integration.unique_id == f"{UUID}:{SITE_KEY}"
    assert init_integration.data[CONF_UUID] == UUID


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


async def test_setup_user_deleted(
    hass: HomeAssistant,
    gateway: FakeGateway,
    mock_config_entry: MockConfigEntry,
    issue_registry: ir.IssueRegistry,
) -> None:
    """Test that the user is told when the gateway no longer has the one of the entry."""
    gateway.set("User/Login", "")
    gateway.set("User/GetNameList", OTHER_USER)
    mock_config_entry.add_to_hass(hass)

    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    assert mock_config_entry.state is ConfigEntryState.SETUP_ERROR
    [flow] = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert flow["step_id"] == "reauth_confirm"
    assert issue_registry.async_get_issue(
        HOMEASSISTANT_DOMAIN,
        f"config_entry_reauth_{DOMAIN}_{mock_config_entry.entry_id}",
    )

    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {CONF_PASSWORD: PASSWORD}
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "unique_id_mismatch"


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(HTTPStatus.INTERNAL_SERVER_ERROR, id="http error"),
        pytest.param("", id="no version"),
        pytest.param(BrokenBody(TimeoutError()), id="stalled body"),
    ],
)
async def test_setup_unknown_version(
    hass: HomeAssistant,
    gateway: FakeGateway,
    mock_config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
    response: GatewayResponse,
) -> None:
    """Test that the gateway keeps its last known version when it does not give it."""
    gateway.set("CoreServices/GetVersion", response)
    mock_config_entry.add_to_hass(hass)
    device_registry.async_get_or_create(
        config_entry_id=mock_config_entry.entry_id,
        identifiers={(DOMAIN, UUID)},
        sw_version=VERSION,
        hw_version=UUID,
    )

    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    hub = device_registry.async_get_device_by_identifier(
        (DOMAIN, UUID), mock_config_entry.entry_id
    )
    assert hub is not None
    assert (hub.sw_version, hub.hw_version) == (VERSION, None)


async def test_setup_keeps_title(hass: HomeAssistant, gateway: FakeGateway) -> None:
    """Test that the name given to the entry by the user is kept."""
    entry = MockConfigEntry(
        domain=DOMAIN, title="My home", data=ENTRY_DATA | {CONF_NAME: SITE_LABEL}
    )
    entry.add_to_hass(hass)

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.title == "My home"


async def test_setup_address_cleaned(hass: HomeAssistant, gateway: FakeGateway) -> None:
    """Test that only the host of a pasted address is kept."""
    entry = MockConfigEntry(
        domain=DOMAIN, data=ENTRY_DATA | {CONF_HOST: f"{HOST}/"}, title=SITE_LABEL
    )
    entry.add_to_hass(hass)

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.data == ENTRY_DATA


@pytest.mark.parametrize(
    ("key", "response", "reason"),
    [
        pytest.param(
            "Account/GetUUID",
            ClientError(),
            f"The gateway at {HOST} cannot be reached",
            id="unreachable",
        ),
        pytest.param(
            "Account/GetUUID",
            TimeoutError(),
            f"The gateway at {HOST} did not answer within 10 seconds",
            id="no answer",
        ),
        pytest.param(
            "User/Login",
            HTTPStatus.BAD_GATEWAY,
            f"The gateway at {HOST} sent an answer that Home Assistant cannot use",
            id="unusable answer",
        ),
        pytest.param(
            "User/Login",
            "",
            f"The gateway at {HOST} refused the saved password",
            id="refused password",
        ),
        pytest.param(
            "Mobile/GetDevicesFromCatg",
            HTTPStatus.BAD_GATEWAY,
            f"The gateway at {HOST} sent an answer that Home Assistant cannot use",
            id="no device category",
        ),
    ],
)
async def test_setup_failure_reason(
    hass: HomeAssistant,
    gateway: FakeGateway,
    mock_config_entry: MockConfigEntry,
    key: str,
    response: GatewayResponse,
    reason: str,
) -> None:
    """Test that a failed setup tells the user its cause."""
    gateway.set(key, response)
    mock_config_entry.add_to_hass(hass)

    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    assert mock_config_entry.reason is not None
    assert mock_config_entry.reason.startswith(reason)
    assert mock_config_entry.error_reason_translation_key is not None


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


async def test_remove_device_of_unread_category(
    hass: HomeAssistant,
    gateway: FakeGateway,
    mock_config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
    hass_ws_client: WebSocketGenerator,
) -> None:
    """Test that no device can be removed while a category cannot be read."""
    assert await async_setup_component(hass, "config", {})
    gateway.set(
        f"Mobile/GetDevicesFromCatg/{LdDeviceCategory.ACTUATOR_LIGHT}",
        HTTPStatus.SERVICE_UNAVAILABLE,
    )
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    light = device_registry.async_get_or_create(
        config_entry_id=mock_config_entry.entry_id,
        identifiers={(DOMAIN, "DEVC_00000000000000000000000000000000401")},
    )

    response = await (await hass_ws_client(hass)).remove_device(light.id)

    assert not response["success"]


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
