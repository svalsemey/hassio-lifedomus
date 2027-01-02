"""Tests for the config flow of the discovered Lifedomus gateways."""

from http import HTTPStatus
from unittest.mock import AsyncMock

from aiohttp import ClientError
from custom_components.lifedomus.const import (
    CONF_HOST,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_SITE_KEY,
    CONF_USER_KEY,
    DOMAIN,
)
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_load_fixture

from homeassistant.config_entries import (
    SOURCE_DHCP,
    SOURCE_IGNORE,
    SOURCE_INTEGRATION_DISCOVERY,
    SOURCE_USER,
    ConfigEntryState,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo

from .conftest import (
    ENTRY_DATA,
    HOST,
    LEGACY_ENTRY_DATA,
    NEW_CERTIFICATE,
    OTHER_HOST,
    OTHER_SITE_KEY,
    PASSWORD,
    SITE_KEY,
    USER_KEY,
    UUID,
    FakeGateway,
    FakeTLS,
    assert_entry_created,
    async_complete_credentials,
)

DHCP_INFO = DhcpServiceInfo(ip=HOST, hostname="lifedomus", macaddress="94c6910a0b0c")

pytestmark = pytest.mark.usefixtures("mock_setup_entry")


async def test_dhcp_discovery(hass: HomeAssistant, gateway: FakeGateway) -> None:
    """Test the setup of a gateway discovered through DHCP."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_DHCP}, data=DHCP_INFO
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "discovery_confirm"
    assert result["description_placeholders"] == {"name": "Lifedomus", "host": HOST}

    gateway.set("Site/GetNameList", "")
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "no_site_configured"}

    gateway.set("Site/GetNameList", await async_load_fixture(hass, "site_list.xml"))
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    result = await async_complete_credentials(hass, result)

    assert_entry_created(result)


async def test_integration_discovery(hass: HomeAssistant, gateway: FakeGateway) -> None:
    """Test a gateway found by the background multicast discovery."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_INTEGRATION_DISCOVERY},
        data={CONF_HOST: HOST, CONF_NAME: "Maison"},
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "discovery_confirm"
    assert result["description_placeholders"] == {"name": "Maison", "host": HOST}


async def test_discovery_host_already_configured(
    hass: HomeAssistant, gateway: FakeGateway, mock_config_entry: MockConfigEntry
) -> None:
    """Test that a host used by an entry is skipped without request."""
    mock_config_entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_DHCP}, data=DHCP_INFO
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert not gateway.requests("Account/GetUUID")


@pytest.mark.parametrize(
    ("setup_error", "state"),
    [
        pytest.param(None, ConfigEntryState.LOADED, id="loaded"),
        pytest.param(ConfigEntryNotReady, ConfigEntryState.SETUP_RETRY, id="retrying"),
        pytest.param(ConfigEntryError, ConfigEntryState.SETUP_ERROR, id="failed"),
    ],
)
async def test_discovery_gateway_moved(
    hass: HomeAssistant,
    gateway: FakeGateway,
    mock_config_entry: MockConfigEntry,
    mock_setup_entry: AsyncMock,
    setup_error: type[Exception] | None,
    state: ConfigEntryState,
) -> None:
    """Test that the entries of a gateway follow its new address."""
    other_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"{UUID}:{OTHER_SITE_KEY}",
        data=ENTRY_DATA | {CONF_HOST: OTHER_HOST, CONF_SITE_KEY: OTHER_SITE_KEY},
    )
    mock_config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        mock_config_entry, data=ENTRY_DATA | {CONF_HOST: OTHER_HOST}
    )
    mock_setup_entry.side_effect = setup_error
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    assert mock_config_entry.state is state
    mock_setup_entry.side_effect = None
    other_entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_DHCP}, data=DHCP_INFO
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert mock_config_entry.data == ENTRY_DATA
    assert other_entry.data[CONF_HOST] == HOST
    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert len(mock_setup_entry.mock_calls) == 2


async def test_discovery_gateway_moved_while_unloaded(
    hass: HomeAssistant,
    gateway: FakeGateway,
    mock_config_entry: MockConfigEntry,
    mock_setup_entry: AsyncMock,
) -> None:
    """Test that an entry that is not set up follows its gateway without being loaded."""
    mock_config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        mock_config_entry, data=ENTRY_DATA | {CONF_HOST: OTHER_HOST}
    )

    await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_DHCP}, data=DHCP_INFO
    )
    await hass.async_block_till_done()

    assert mock_config_entry.data == ENTRY_DATA
    assert mock_config_entry.state is ConfigEntryState.NOT_LOADED
    mock_setup_entry.assert_not_called()


@pytest.mark.parametrize(
    "recorded",
    [
        pytest.param(ENTRY_DATA, id="other certificate"),
        pytest.param(LEGACY_ENTRY_DATA, id="no certificate"),
    ],
)
async def test_discovery_uuid_usurped(
    hass: HomeAssistant,
    gateway: FakeGateway,
    tls: FakeTLS,
    mock_setup_entry: AsyncMock,
    recorded: dict[str, str],
) -> None:
    """Test that an entry does not follow a device only announcing its UUID."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"{UUID}:{SITE_KEY}",
        data=recorded | {CONF_HOST: OTHER_HOST},
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    tls.certificate = NEW_CERTIFICATE

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_DHCP}, data=DHCP_INFO
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data == recorded | {CONF_HOST: OTHER_HOST}
    assert len(mock_setup_entry.mock_calls) == 1


async def test_discovery_hostname_entry_unchanged(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """Test that an entry configured with a hostname keeps it."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"{UUID}:{SITE_KEY}",
        data=ENTRY_DATA | {CONF_HOST: "lifedomus.lan"},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_DHCP}, data=DHCP_INFO
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == "lifedomus.lan"


async def test_discovery_not_a_gateway(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """Test that a device without the gateway API is skipped."""
    gateway.set("Account/GetUUID", ClientError())

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_DHCP}, data=DHCP_INFO
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "cannot_connect"


async def test_discovery_ignored_gateway(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """Test that an ignored gateway is not offered again."""
    MockConfigEntry(domain=DOMAIN, source=SOURCE_IGNORE, unique_id=UUID).add_to_hass(
        hass
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_DHCP}, data=DHCP_INFO
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_discovery_during_user_flow(
    hass: HomeAssistant, gateway: FakeGateway, mock_discovery: AsyncMock
) -> None:
    """Test that a gateway being configured manually is not offered."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: HOST}
    )
    assert result["step_id"] == "site_select"

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_DHCP}, data=DHCP_INFO
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_in_progress"


async def test_discovered_gateway_set_up_manually(
    hass: HomeAssistant, gateway: FakeGateway, mock_discovery: AsyncMock
) -> None:
    """Test that a gateway is no longer offered once it is set up manually."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_DHCP}, data=DHCP_INFO
    )
    assert result["step_id"] == "discovery_confirm"

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: HOST}
    )
    result = await async_complete_credentials(hass, result)

    assert_entry_created(result)
    assert not hass.config_entries.flow.async_progress()


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(ClientError(), id="unreachable"),
        pytest.param(TimeoutError(), id="no answer"),
    ],
)
async def test_discovered_gateway_lost(
    hass: HomeAssistant, gateway: FakeGateway, error: Exception
) -> None:
    """Test that a gateway lost after the choice of its site is offered again."""
    gateway.set(f"{HOST}/User/GetNameList", [HTTPStatus.SERVICE_UNAVAILABLE, error])

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_DHCP}, data=DHCP_INFO
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SITE_KEY: SITE_KEY}
    )
    assert result["step_id"] == "site_select"
    assert result["errors"] == {"base": "invalid_response"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SITE_KEY: SITE_KEY}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "cannot_connect"

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_INTEGRATION_DISCOVERY},
        data={CONF_HOST: OTHER_HOST, CONF_NAME: "Maison"},
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "discovery_confirm"


async def test_discovered_gateway_reset(
    hass: HomeAssistant, gateway: FakeGateway, tls: FakeTLS
) -> None:
    """Test that a gateway whose certificate changes during its setup is offered again."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_DHCP}, data=DHCP_INFO
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SITE_KEY: SITE_KEY}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USER_KEY: USER_KEY}
    )
    tls.certificate = NEW_CERTIFICATE
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: PASSWORD}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "cannot_connect"
    assert not gateway.requests("User/Login")

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_DHCP}, data=DHCP_INFO
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "discovery_confirm"


async def test_discovery_already_offered(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """Test that a gateway found by both discoveries is offered once."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_DHCP}, data=DHCP_INFO
    )
    assert result["type"] is FlowResultType.FORM

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_INTEGRATION_DISCOVERY},
        data={CONF_HOST: OTHER_HOST, CONF_NAME: "Maison"},
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_in_progress"
