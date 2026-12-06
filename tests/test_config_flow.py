"""Tests for the Lifedomus config flow."""

import hashlib
from http import HTTPStatus
from unittest.mock import AsyncMock

from aiohttp import ClientError
from custom_components.lifedomus.config_flow import CLEAR_ALARM_CODE
from custom_components.lifedomus.const import (
    CONF_ALARM_CODE,
    CONF_CERTIFICATE_FINGERPRINT,
    CONF_HOST,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_SITE_KEY,
    CONF_SSH_HOST_KEY,
    CONF_USER_KEY,
    CONF_VERSION,
    DOMAIN,
    MANUAL_SELECT_VALUE,
    LdDeviceCategory,
)
from custom_components.lifedomus.discovery import LifedomusDiscoveredDevice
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
from homeassistant.data_entry_flow import FlowResult, FlowResultType
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo

from .conftest import (
    ALARM_CODE,
    CERTIFICATE,
    ENTRY_DATA,
    HOST,
    PASSWORD,
    SITE_KEY,
    SITE_LABEL,
    USER_KEY,
    UUID,
    FakeGateway,
    FakeTLS,
)

OTHER_HOST = "192.168.1.20"
ALARM_DEVICES = f"Mobile/GetDevicesFromCatg/{LdDeviceCategory.SURVEILLANCE_PROTECTION}"
ACCESS_LEVEL = "Mobile/GetAlarmeAccessLevel"
DHCP_INFO = DhcpServiceInfo(ip=HOST, hostname="lifedomus", macaddress="94c6910a0b0c")

pytestmark = pytest.mark.usefixtures("mock_setup_entry")


async def _async_complete_credentials(
    hass: HomeAssistant, result: FlowResult
) -> FlowResult:
    """Select the site and the user, then submit the password."""
    assert result["step_id"] == "site_select"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SITE_KEY: SITE_KEY}
    )
    assert result["step_id"] == "user_select"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USER_KEY: USER_KEY}
    )
    assert result["step_id"] == "password"
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: PASSWORD}
    )


def _assert_entry_created(result: FlowResult, alarm_code: str = "") -> None:
    """Check the config entry created for the test site."""
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == SITE_LABEL
    assert result["data"] == ENTRY_DATA | {CONF_ALARM_CODE: alarm_code}
    assert result["result"].unique_id == f"{UUID}:{SITE_KEY}"


async def test_user_flow_discovered_gateway(
    hass: HomeAssistant,
    gateway: FakeGateway,
    mock_discovery: AsyncMock,
    mock_setup_entry: AsyncMock,
) -> None:
    """Test the setup of a discovered gateway without alarm panel."""
    mock_discovery.return_value = [LifedomusDiscoveredDevice("Lifedomus", HOST, UUID)]

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: HOST}
    )
    result = await _async_complete_credentials(hass, result)

    _assert_entry_created(result)
    assert PASSWORD in gateway.requests("User/Login")[0]
    assert len(mock_setup_entry.mock_calls) == 1


async def test_user_flow_manual_host_option(
    hass: HomeAssistant, gateway: FakeGateway, mock_discovery: AsyncMock
) -> None:
    """Test the manual host entry chosen among the discovered gateways."""
    mock_discovery.return_value = [
        LifedomusDiscoveredDevice("Lifedomus", OTHER_HOST, UUID)
    ]

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: MANUAL_SELECT_VALUE}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "gateway_manual"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: f"  {HOST} "}
    )
    result = await _async_complete_credentials(hass, result)

    _assert_entry_created(result)


@pytest.mark.parametrize(
    ("key", "response", "error"),
    [
        ("Account/GetUUID", ClientError(), "cannot_connect"),
        ("Site/GetNameList", "", "no_site_configured"),
        (
            "Site/GetNameList",
            "<return><site_key>SITE_1</site_key><label>Home</label></return>",
            "cannot_connect",
        ),
    ],
)
async def test_user_flow_gateway_errors(
    hass: HomeAssistant,
    gateway: FakeGateway,
    mock_discovery: AsyncMock,
    key: str,
    response: str | Exception,
    error: str,
) -> None:
    """Test the errors of the selected gateway and the recovery."""
    mock_discovery.return_value = [LifedomusDiscoveredDevice("Lifedomus", HOST, UUID)]
    original = gateway.responses[key]
    gateway.set(key, response)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: HOST}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": error}

    gateway.set(key, original)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: HOST}
    )
    result = await _async_complete_credentials(hass, result)

    _assert_entry_created(result)


@pytest.mark.parametrize(
    ("key", "response", "error", "placeholders"),
    [
        ("Account/GetUUID", ClientError(), "cannot_connect", {}),
        (
            "Account/GetUUID",
            TimeoutError(),
            "request_timeout",
            {"request": "Account/GetUUID", "timeout": "10"},
        ),
        (
            "Account/GetUUID",
            HTTPStatus.SERVICE_UNAVAILABLE,
            "invalid_response",
            {"request": "Account/GetUUID"},
        ),
        ("Account/GetUUID", "", "invalid_response", {"request": "Account/GetUUID"}),
        (
            "Account/GetUUID",
            "<return/>",
            "invalid_response",
            {"request": "Account/GetUUID"},
        ),
        (
            "Account/GetUUID",
            "<return>\n </return>",
            "invalid_response",
            {"request": "Account/GetUUID"},
        ),
        (
            "CoreServices/GetVersion",
            b"<html/>",
            "invalid_response",
            {"request": "CoreServices/GetVersion"},
        ),
        ("Site/GetNameList", "", "no_site_configured", {}),
    ],
)
async def test_manual_host_errors(
    hass: HomeAssistant,
    gateway: FakeGateway,
    mock_discovery: AsyncMock,
    key: str,
    response: str | bytes | HTTPStatus | Exception,
    error: str,
    placeholders: dict[str, str],
) -> None:
    """Test the errors of a manually entered host, naming the failed request, and the recovery."""
    gateway.set(f"{OTHER_HOST}/{key}", response)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["step_id"] == "gateway_manual"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: OTHER_HOST}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "gateway_manual"
    assert result["errors"] == {"base": error}
    assert result["description_placeholders"] == placeholders

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: HOST}
    )
    result = await _async_complete_credentials(hass, result)

    _assert_entry_created(result)


async def test_certificate_unreadable(
    hass: HomeAssistant, gateway: FakeGateway, tls: FakeTLS, mock_discovery: AsyncMock
) -> None:
    """Test that a gateway whose certificate cannot be read cannot be reached."""
    tls.error = OSError("Connection refused")

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: HOST}
    )

    assert result["errors"] == {"base": "cannot_connect"}
    assert not gateway.requests("Account/GetUUID")


async def test_site_already_configured(
    hass: HomeAssistant,
    gateway: FakeGateway,
    mock_discovery: AsyncMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test the abort when the selected site is already configured."""
    mock_config_entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: HOST}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SITE_KEY: SITE_KEY}
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        (HTTPStatus.INTERNAL_SERVER_ERROR, "cannot_connect"),
        ("", "no_user_configured"),
        (
            "<return><user_key>USER_1</user_key><nickname>Bob</nickname></return>",
            "cannot_connect",
        ),
    ],
)
async def test_user_select_aborts(
    hass: HomeAssistant,
    gateway: FakeGateway,
    mock_discovery: AsyncMock,
    response: str | HTTPStatus,
    reason: str,
) -> None:
    """Test the aborts when the users of the site cannot be listed."""
    gateway.set("User/GetNameList", response)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: HOST}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SITE_KEY: SITE_KEY}
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == reason


@pytest.mark.parametrize(
    ("response", "error"),
    [
        ("", "invalid_auth"),
        (HTTPStatus.SERVICE_UNAVAILABLE, "invalid_response"),
        ("<return>not-a-session-key</return>", "cannot_connect"),
    ],
)
async def test_password_errors(
    hass: HomeAssistant,
    gateway: FakeGateway,
    mock_discovery: AsyncMock,
    response: str | HTTPStatus,
    error: str,
) -> None:
    """Test the login errors and the recovery."""
    original = gateway.responses["User/Login"]
    gateway.set("User/Login", response)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: HOST}
    )
    result = await _async_complete_credentials(hass, result)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "password"
    assert result["errors"] == {"base": error}

    gateway.set("User/Login", original)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: PASSWORD}
    )

    _assert_entry_created(result)


async def test_empty_password(
    hass: HomeAssistant, gateway: FakeGateway, mock_discovery: AsyncMock
) -> None:
    """Test that an empty password is refused without contacting the gateway."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: HOST}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SITE_KEY: SITE_KEY}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USER_KEY: USER_KEY}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: ""}
    )

    assert result["errors"] == {"base": "invalid_auth"}
    assert not gateway.requests("User/Login")


async def test_alarm_code(
    hass: HomeAssistant, gateway: FakeGateway, mock_discovery: AsyncMock
) -> None:
    """Test the alarm code validation and its storage."""
    gateway.set(ALARM_DEVICES, await async_load_fixture(hass, "devices_alarm.xml"))
    gateway.set(ACCESS_LEVEL, "<return>NONE</return>")

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: HOST}
    )
    result = await _async_complete_credentials(hass, result)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "alarm_code"
    assert CLEAR_ALARM_CODE not in result["data_schema"].schema

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ALARM_CODE: "12ab56"}
    )
    assert result["errors"] == {CONF_ALARM_CODE: "invalid_alarm_code"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ALARM_CODE: ALARM_CODE}
    )
    assert result["errors"] == {"base": "alarm_code_denied"}

    gateway.set(ACCESS_LEVEL, HTTPStatus.SERVICE_UNAVAILABLE)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ALARM_CODE: ALARM_CODE}
    )
    assert result["errors"] == {"base": "cannot_connect"}

    gateway.set(ACCESS_LEVEL, "<return>user</return>")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ALARM_CODE: f" {ALARM_CODE} "}
    )

    _assert_entry_created(result, ALARM_CODE)
    assert ALARM_CODE in gateway.requests(ACCESS_LEVEL)[-1]


async def test_alarm_code_skipped(
    hass: HomeAssistant, gateway: FakeGateway, mock_discovery: AsyncMock
) -> None:
    """Test the setup without alarm code when the field is left empty."""
    gateway.set(ALARM_DEVICES, await async_load_fixture(hass, "devices_alarm.xml"))

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: HOST}
    )
    result = await _async_complete_credentials(hass, result)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ALARM_CODE: ""}
    )

    _assert_entry_created(result)
    assert not gateway.requests(ACCESS_LEVEL)


async def test_alarm_detection_failure(
    hass: HomeAssistant, gateway: FakeGateway, mock_discovery: AsyncMock
) -> None:
    """Test the setup without alarm step when the alarm panel cannot be listed."""
    gateway.set(ALARM_DEVICES, HTTPStatus.SERVICE_UNAVAILABLE)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: HOST}
    )
    result = await _async_complete_credentials(hass, result)

    _assert_entry_created(result)


async def test_reauth_flow(
    hass: HomeAssistant,
    gateway: FakeGateway,
    mock_config_entry: MockConfigEntry,
    mock_setup_entry: AsyncMock,
) -> None:
    """Test the reauthentication with a wrong, then a correct password."""
    mock_config_entry.add_to_hass(hass)
    original = gateway.responses["User/Login"]
    gateway.set("User/Login", "")

    result = await mock_config_entry.start_reauth_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"
    assert result["description_placeholders"] == {"host": HOST, "name": SITE_LABEL}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: "wrong"}
    )
    assert result["errors"] == {"base": "invalid_auth"}

    gateway.set("User/Login", original)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: "new-secret"}
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert mock_config_entry.data[CONF_PASSWORD] == "new-secret"
    assert len(mock_setup_entry.mock_calls) == 1


@pytest.mark.parametrize(
    ("alarm_input", "expected_code"),
    [
        ({CONF_ALARM_CODE: "", CLEAR_ALARM_CODE: False}, ALARM_CODE),
        ({CONF_ALARM_CODE: "", CLEAR_ALARM_CODE: True}, ""),
        ({CONF_ALARM_CODE: "654321"}, "654321"),
    ],
)
async def test_reconfigure_flow(
    hass: HomeAssistant,
    gateway: FakeGateway,
    alarm_input: dict[str, str | bool],
    expected_code: str,
) -> None:
    """Test the host change with the alarm code kept, cleared or replaced."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"{UUID}:{SITE_KEY}",
        data=ENTRY_DATA | {CONF_ALARM_CODE: ALARM_CODE, CONF_VERSION: "4.0"},
    )
    entry.add_to_hass(hass)
    gateway.set(ALARM_DEVICES, await async_load_fixture(hass, "devices_alarm.xml"))
    gateway.set(ACCESS_LEVEL, "<return>USER</return>")

    result = await entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: OTHER_HOST}
    )
    assert result["step_id"] == "alarm_code"
    assert CLEAR_ALARM_CODE in result["data_schema"].schema

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], alarm_input
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data == ENTRY_DATA | {
        CONF_HOST: OTHER_HOST,
        CONF_ALARM_CODE: expected_code,
    }


@pytest.mark.parametrize(
    ("certificate", "keeps_host_key"),
    [(CERTIFICATE, True), (b"reset gateway certificate", False)],
)
async def test_reconfigure_certificate(
    hass: HomeAssistant,
    gateway: FakeGateway,
    tls: FakeTLS,
    certificate: bytes,
    keeps_host_key: bool,
) -> None:
    """Test that the certificate is recorded again, with the SSH host key of a reset gateway dropped."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"{UUID}:{SITE_KEY}",
        data=ENTRY_DATA | {CONF_SSH_HOST_KEY: "ssh-ed25519 AAAA"},
    )
    entry.add_to_hass(hass)
    tls.certificate = certificate

    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: OTHER_HOST}
    )

    assert result["reason"] == "reconfigure_successful"
    assert (
        entry.data[CONF_CERTIFICATE_FINGERPRINT]
        == hashlib.sha256(certificate).hexdigest()
    )
    assert (CONF_SSH_HOST_KEY in entry.data) is keeps_host_key


async def test_reconfigure_without_alarm_panel(
    hass: HomeAssistant, gateway: FakeGateway, mock_config_entry: MockConfigEntry
) -> None:
    """Test the host change on a site without alarm panel."""
    mock_config_entry.add_to_hass(hass)

    result = await mock_config_entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: OTHER_HOST}
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert mock_config_entry.data == ENTRY_DATA | {CONF_HOST: OTHER_HOST}


@pytest.mark.parametrize(
    ("key", "response", "error"),
    [
        ("Account/GetUUID", ClientError(), "cannot_connect"),
        ("User/Login", "", "invalid_auth"),
    ],
)
async def test_reconfigure_errors(
    hass: HomeAssistant,
    gateway: FakeGateway,
    mock_config_entry: MockConfigEntry,
    key: str,
    response: str | Exception,
    error: str,
) -> None:
    """Test the errors of the new host and the recovery."""
    mock_config_entry.add_to_hass(hass)
    gateway.set(f"{OTHER_HOST}/{key}", response)

    result = await mock_config_entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: OTHER_HOST}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: HOST}
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"


async def test_reconfigure_other_gateway(
    hass: HomeAssistant, gateway: FakeGateway, mock_config_entry: MockConfigEntry
) -> None:
    """Test the abort when the new host leads to another gateway."""
    mock_config_entry.add_to_hass(hass)
    gateway.set(f"{OTHER_HOST}/Account/GetUUID", "<return>other-gateway</return>")

    result = await mock_config_entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: OTHER_HOST}
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "unique_id_mismatch"
    assert mock_config_entry.data == ENTRY_DATA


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
    result = await _async_complete_credentials(hass, result)

    _assert_entry_created(result)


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


async def test_discovery_gateway_moved(
    hass: HomeAssistant,
    gateway: FakeGateway,
    mock_config_entry: MockConfigEntry,
    mock_setup_entry: AsyncMock,
) -> None:
    """Test that the entries of a gateway follow its new address."""
    mock_config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        mock_config_entry, data=ENTRY_DATA | {CONF_HOST: OTHER_HOST}
    )
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    assert mock_config_entry.state is ConfigEntryState.LOADED

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_DHCP}, data=DHCP_INFO
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert mock_config_entry.data[CONF_HOST] == HOST
    assert len(mock_setup_entry.mock_calls) == 2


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
