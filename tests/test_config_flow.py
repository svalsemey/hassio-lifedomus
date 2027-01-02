"""Tests for the setup of a Lifedomus gateway by the user."""

from http import HTTPStatus
from unittest.mock import AsyncMock

from aiohttp import ClientError
from custom_components.lifedomus.const import (
    CONF_ALARM_CODE,
    CONF_HOST,
    CONF_PASSWORD,
    CONF_SITE_KEY,
    CONF_USER_KEY,
    DOMAIN,
    MANUAL_SELECT_VALUE,
)
from custom_components.lifedomus.discovery import LifedomusDiscoveredDevice
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_load_fixture,
    load_fixture,
)

from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.selector import TextSelectorType

from .conftest import (
    ACCESS_LEVEL,
    ALARM_CODE,
    ALARM_DEVICE_KEY,
    ALARM_DEVICES,
    ENTRY_DATA,
    HOST,
    NEW_UUID,
    OTHER_HOST,
    PASSWORD,
    SITE_KEY,
    USER_KEY,
    USER_NAME,
    UUID,
    FakeGateway,
    FakeTLS,
    assert_entry_created,
    async_complete_credentials,
)

KEYPAD = (
    "<device><device_key>DEVC_00000000000000000000000000000000901</device_key>"
    "<device_clsid>CLSID-DEVC-S-PR06</device_clsid><label>Keypad</label></device>"
)
pytestmark = pytest.mark.usefixtures("mock_setup_entry")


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
    result = await async_complete_credentials(hass, result)

    assert_entry_created(result)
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
    result = await async_complete_credentials(hass, result)

    assert_entry_created(result)


@pytest.mark.parametrize(
    ("key", "response", "error"),
    [
        pytest.param(
            "Account/GetUUID", ClientError(), "cannot_connect", id="unreachable"
        ),
        pytest.param("Site/GetNameList", "", "no_site_configured", id="no site"),
        pytest.param(
            "Site/GetNameList",
            "<return><site_key>SITE_1</site_key><label>Home</label></return>",
            "invalid_response",
            id="malformed site key",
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
    result = await async_complete_credentials(hass, result)

    assert_entry_created(result)


@pytest.mark.parametrize(
    ("key", "response", "error", "placeholders"),
    [
        pytest.param(
            "Account/GetUUID",
            ClientError(),
            "cannot_connect",
            {"host": OTHER_HOST},
            id="unreachable",
        ),
        pytest.param(
            "Account/GetUUID",
            TimeoutError(),
            "request_timeout",
            {"host": OTHER_HOST, "request": "Account/GetUUID", "timeout": "10"},
            id="no answer",
        ),
        pytest.param(
            "Account/GetUUID",
            HTTPStatus.SERVICE_UNAVAILABLE,
            "invalid_response",
            {"host": OTHER_HOST, "request": "Account/GetUUID"},
            id="http error",
        ),
        pytest.param(
            "Account/GetUUID",
            "",
            "invalid_response",
            {"host": OTHER_HOST, "request": "Account/GetUUID"},
            id="empty body",
        ),
        pytest.param(
            "Account/GetUUID",
            "<return/>",
            "invalid_response",
            {"host": OTHER_HOST, "request": "Account/GetUUID"},
            id="empty value",
        ),
        pytest.param(
            "Account/GetUUID",
            "<return>\n </return>",
            "invalid_response",
            {"host": OTHER_HOST, "request": "Account/GetUUID"},
            id="blank value",
        ),
        pytest.param(
            "CoreServices/GetVersion",
            b"<html/>",
            "invalid_response",
            {"host": OTHER_HOST, "request": "CoreServices/GetVersion"},
            id="not soap",
        ),
        pytest.param("Site/GetNameList", "", "no_site_configured", {}, id="no site"),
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
    result = await async_complete_credentials(hass, result)

    assert_entry_created(result)


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(OSError("Connection refused"), id="refused"),
        pytest.param(UnicodeError("label empty"), id="invalid host"),
        pytest.param(ValueError("server_hostname missing"), id="empty host"),
    ],
)
async def test_certificate_unreadable(
    hass: HomeAssistant,
    gateway: FakeGateway,
    tls: FakeTLS,
    mock_discovery: AsyncMock,
    error: Exception,
) -> None:
    """Test that a gateway whose certificate cannot be read cannot be reached."""
    tls.error = error

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: HOST}
    )

    assert result["errors"] == {"base": "cannot_connect"}
    assert not gateway.requests("Account/GetUUID")


@pytest.mark.parametrize(
    "uuid",
    [
        pytest.param(UUID, id="same gateway"),
        pytest.param(NEW_UUID, id="replacing gateway"),
    ],
)
async def test_site_already_configured(
    hass: HomeAssistant,
    gateway: FakeGateway,
    mock_discovery: AsyncMock,
    mock_config_entry: MockConfigEntry,
    uuid: str,
) -> None:
    """Test the abort when the selected site is already configured."""
    mock_config_entry.add_to_hass(hass)
    gateway.set("Account/GetUUID", f"<return>{uuid}</return>")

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
    "address",
    [
        pytest.param(f"{HOST}/", id="trailing slash"),
        pytest.param(f"https://{HOST}:8443/DomoBox/", id="url"),
        pytest.param(f" {HOST}:8443 ", id="port"),
    ],
)
async def test_pasted_address(
    hass: HomeAssistant, gateway: FakeGateway, mock_discovery: AsyncMock, address: str
) -> None:
    """Test that only the host of a pasted address is kept."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: address}
    )
    result = await async_complete_credentials(hass, result)

    assert_entry_created(result)


@pytest.mark.parametrize(
    "address",
    [
        pytest.param(f"[{HOST}", id="unclosed bracket"),
        pytest.param(f"[{HOST}]@", id="empty host"),
    ],
)
async def test_malformed_address(
    hass: HomeAssistant, tls: FakeTLS, mock_discovery: AsyncMock, address: str
) -> None:
    """Test that an address that cannot be read is reported on the form."""
    tls.error = OSError("Name or service not known")

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: address}
    )

    assert result["step_id"] == "gateway_manual"
    assert result["errors"] == {"base": "cannot_connect"}


async def test_no_user(
    hass: HomeAssistant, gateway: FakeGateway, mock_discovery: AsyncMock
) -> None:
    """Test the abort when the site has no user."""
    gateway.set("User/GetNameList", "")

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
    assert result["reason"] == "no_user_configured"


@pytest.mark.parametrize(
    ("response", "error"),
    [
        pytest.param(ClientError(), "cannot_connect", id="unreachable"),
        pytest.param(TimeoutError(), "request_timeout", id="no answer"),
        pytest.param(
            "<return><user_key>USER_1</user_key><nickname>Bob</nickname></return>",
            "invalid_response",
            id="malformed user key",
        ),
    ],
)
async def test_user_list_errors(
    hass: HomeAssistant,
    gateway: FakeGateway,
    mock_discovery: AsyncMock,
    response: str | Exception,
    error: str,
) -> None:
    """Test that the site can be chosen again when its users cannot be listed."""
    original = gateway.responses["User/GetNameList"]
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
    assert result["step_id"] == "site_select"
    assert result["errors"] == {"base": error}
    assert result["description_placeholders"]["host"] == HOST

    gateway.set("User/GetNameList", original)
    result = await async_complete_credentials(hass, result)

    assert_entry_created(result)


@pytest.mark.parametrize(
    ("response", "error"),
    [
        pytest.param("", "invalid_auth", id="refused password"),
        pytest.param(
            HTTPStatus.SERVICE_UNAVAILABLE, "invalid_response", id="http error"
        ),
        pytest.param(
            "<return>not-a-session-key</return>",
            "invalid_response",
            id="malformed session key",
        ),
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
    result = await async_complete_credentials(hass, result)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "password"
    assert result["errors"] == {"base": error}
    assert result["description_placeholders"]["user"] == USER_NAME

    gateway.set("User/Login", original)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: PASSWORD}
    )

    assert_entry_created(result)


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
    result = await async_complete_credentials(hass, result)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "alarm_code"
    [(field, selector)] = result["data_schema"].schema.items()
    assert field == CONF_ALARM_CODE
    assert field.visible is None
    assert selector.config["type"] == TextSelectorType.PASSWORD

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
    assert result["errors"] == {"base": "invalid_response"}
    assert result["description_placeholders"] == {
        "host": HOST,
        "request": ACCESS_LEVEL,
    }

    gateway.set(ACCESS_LEVEL, "<return>user</return>")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ALARM_CODE: f" {ALARM_CODE} "}
    )

    assert_entry_created(result, ALARM_CODE)
    assert ALARM_CODE in gateway.requests(ACCESS_LEVEL)[-1]


async def test_alarm_password_refused(
    hass: HomeAssistant, gateway: FakeGateway, mock_discovery: AsyncMock
) -> None:
    """Test that a password refused at the alarm step is asked for again."""
    gateway.set(ALARM_DEVICES, await async_load_fixture(hass, "devices_alarm.xml"))
    gateway.set(ACCESS_LEVEL, [HTTPStatus.FORBIDDEN, "<return>USER</return>"])
    session = gateway.responses["User/Login"]
    gateway.set("User/Login", [session, "", session])

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: HOST}
    )
    result = await async_complete_credentials(hass, result)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ALARM_CODE: ALARM_CODE}
    )
    assert result["step_id"] == "password"
    assert result["errors"] == {"base": "invalid_auth"}
    assert result["description_placeholders"]["user"] == USER_NAME

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: "new-secret"}
    )
    assert result["step_id"] == "alarm_code"
    assert not result["errors"]
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ALARM_CODE: ALARM_CODE}
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == ENTRY_DATA | {
        CONF_ALARM_CODE: ALARM_CODE,
        CONF_PASSWORD: "new-secret",
    }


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
    result = await async_complete_credentials(hass, result)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ALARM_CODE: ""}
    )

    assert_entry_created(result)
    assert not gateway.requests(ACCESS_LEVEL)


@pytest.mark.parametrize(
    ("code", "alarm_devices", "expected_code"),
    [
        pytest.param("", "", "", id="skipped"),
        pytest.param(
            ALARM_CODE, load_fixture("devices_alarm.xml"), ALARM_CODE, id="panel"
        ),
        pytest.param(ALARM_CODE, "", "", id="no panel"),
    ],
)
async def test_alarm_detection_failure(
    hass: HomeAssistant,
    gateway: FakeGateway,
    mock_discovery: AsyncMock,
    code: str,
    alarm_devices: str,
    expected_code: str,
) -> None:
    """Test that a failed detection of the alarm is shown, then tried again with a code."""
    gateway.set(
        ALARM_DEVICES, [HTTPStatus.BAD_GATEWAY, HTTPStatus.BAD_GATEWAY, alarm_devices]
    )
    gateway.set(ACCESS_LEVEL, "<return>USER</return>")

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: HOST}
    )
    result = await async_complete_credentials(hass, result)
    assert result["step_id"] == "alarm_code"
    assert result["errors"] == {"base": "invalid_response"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ALARM_CODE: ALARM_CODE}
    )
    assert result["step_id"] == "alarm_code"
    assert result["errors"] == {"base": "invalid_response"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ALARM_CODE: code}
    )

    assert_entry_created(result, expected_code)


async def test_alarm_keypad(
    hass: HomeAssistant, gateway: FakeGateway, mock_discovery: AsyncMock
) -> None:
    """Test that the code is checked by the panel, not by a keypad listed before it."""
    gateway.set(
        ALARM_DEVICES,
        (await async_load_fixture(hass, "devices_alarm.xml")).replace(
            "<return>", f"<return>{KEYPAD}", 1
        ),
    )
    gateway.set(ACCESS_LEVEL, "<return>USER</return>")

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: HOST}
    )
    result = await async_complete_credentials(hass, result)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ALARM_CODE: ALARM_CODE}
    )

    assert_entry_created(result, ALARM_CODE)
    [request] = gateway.requests(ACCESS_LEVEL)
    assert ALARM_DEVICE_KEY in request


async def test_alarm_keypad_alone(
    hass: HomeAssistant, gateway: FakeGateway, mock_discovery: AsyncMock
) -> None:
    """Test that no alarm code is asked for a keypad without panel."""
    gateway.set(ALARM_DEVICES, f"<return>{KEYPAD}</return>")

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: HOST}
    )
    result = await async_complete_credentials(hass, result)

    assert_entry_created(result)
