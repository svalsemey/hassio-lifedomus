"""Tests for the reconfiguration of a Lifedomus entry."""

from collections.abc import Generator
import hashlib
from http import HTTPStatus
from unittest.mock import AsyncMock, patch

from aiohttp import ClientError
import asyncssh
from custom_components.lifedomus.config_flow import CLEAR_ALARM_CODE
from custom_components.lifedomus.const import (
    CONF_ALARM_CODE,
    CONF_CERTIFICATE_FINGERPRINT,
    CONF_HOST,
    CONF_PASSWORD,
    CONF_SSH_HOST_KEY,
    CONF_UUID,
    CONF_VERSION,
    DOMAIN,
    LD_REQUEST_TIMEOUT_S,
)
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_load_fixture,
    get_schema_suggested_value,
)

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from .conftest import (
    ACCESS_LEVEL,
    ALARM_CODE,
    ALARM_DEVICES,
    CERTIFICATE,
    ENTRY_DATA,
    HOST,
    LEGACY_ENTRY_DATA,
    NEW_CERTIFICATE,
    NEW_CERTIFICATE_FINGERPRINT,
    NEW_UUID,
    OTHER_HOST,
    OTHER_SITE_KEY,
    OTHER_USER,
    SESSION_KEY,
    SITE_KEY,
    USER_NAME,
    UUID,
    FakeGateway,
    FakeTLS,
)

HOST_KEY = asyncssh.generate_private_key("ssh-ed25519").convert_to_public()
HOST_KEY_TEXT = HOST_KEY.export_public_key().decode().strip()

pytestmark = pytest.mark.usefixtures("mock_setup_entry")


@pytest.fixture(name="ssh_host_key")
def ssh_host_key_fixture() -> Generator[AsyncMock]:
    """Return the SSH host key read when the identity of a gateway is shown."""
    with patch(
        "custom_components.lifedomus.repairs.asyncssh.get_server_host_key",
        return_value=HOST_KEY,
    ) as mock_get_key:
        yield mock_get_key


@pytest.mark.parametrize(
    ("alarm_input", "expected_code"),
    [
        pytest.param(
            {CONF_ALARM_CODE: "", CLEAR_ALARM_CODE: False}, ALARM_CODE, id="kept"
        ),
        pytest.param({CLEAR_ALARM_CODE: True}, "", id="cleared"),
        pytest.param(
            {CONF_ALARM_CODE: "654321", CLEAR_ALARM_CODE: True},
            "",
            id="cleared after typing another one",
        ),
        pytest.param({CONF_ALARM_CODE: "654321"}, "654321", id="replaced"),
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
    assert {str(field): field.visible for field in result["data_schema"].schema} == {
        CONF_ALARM_CODE: {"field": CLEAR_ALARM_CODE, "value": False},
        CLEAR_ALARM_CODE: None,
    }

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
    "recorded",
    [
        pytest.param(ENTRY_DATA, id="same certificate"),
        pytest.param(LEGACY_ENTRY_DATA, id="first contact"),
    ],
)
async def test_reconfigure_same_gateway(
    hass: HomeAssistant, gateway: FakeGateway, recorded: dict[str, str]
) -> None:
    """Test that the gateway of the entry keeps its SSH host key."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"{UUID}:{SITE_KEY}",
        data=recorded | {CONF_SSH_HOST_KEY: HOST_KEY_TEXT},
    )
    entry.add_to_hass(hass)

    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: OTHER_HOST}
    )

    assert result["reason"] == "reconfigure_successful"
    assert entry.data == ENTRY_DATA | {
        CONF_HOST: OTHER_HOST,
        CONF_SSH_HOST_KEY: HOST_KEY_TEXT,
    }


async def test_reconfigure_keeps_new_host_key(
    hass: HomeAssistant, gateway: FakeGateway, mock_config_entry: MockConfigEntry
) -> None:
    """Test that an SSH host key recorded while the flow is open is kept."""
    mock_config_entry.add_to_hass(hass)
    gateway.set(ALARM_DEVICES, await async_load_fixture(hass, "devices_alarm.xml"))

    result = await mock_config_entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: HOST}
    )
    assert result["step_id"] == "alarm_code"
    hass.config_entries.async_update_entry(
        mock_config_entry, data=ENTRY_DATA | {CONF_SSH_HOST_KEY: HOST_KEY_TEXT}
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    assert result["reason"] == "reconfigure_successful"
    assert mock_config_entry.data == ENTRY_DATA | {CONF_SSH_HOST_KEY: HOST_KEY_TEXT}


@pytest.mark.parametrize(
    ("recorded", "uuid"),
    [
        pytest.param(ENTRY_DATA, UUID, id="reset gateway"),
        pytest.param(ENTRY_DATA, NEW_UUID, id="replaced gateway"),
        pytest.param(
            LEGACY_ENTRY_DATA, NEW_UUID, id="replaced gateway without certificate"
        ),
    ],
)
@pytest.mark.parametrize(
    ("host_key", "displayed_host_key", "recorded_host_key"),
    [
        pytest.param(
            HOST_KEY,
            HOST_KEY.get_fingerprint(),
            {CONF_SSH_HOST_KEY: HOST_KEY_TEXT},
            id="ssh key",
        ),
        pytest.param(OSError("Connection refused"), "—", {}, id="no ssh key"),
    ],
)
async def test_reconfigure_identity(
    hass: HomeAssistant,
    gateway: FakeGateway,
    tls: FakeTLS,
    ssh_host_key: AsyncMock,
    recorded: dict[str, str],
    uuid: str,
    host_key: asyncssh.SSHKey | OSError,
    displayed_host_key: str,
    recorded_host_key: dict[str, str],
) -> None:
    """Test that another identity is confirmed before the password is sent."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"{UUID}:{SITE_KEY}",
        data=recorded | {CONF_SSH_HOST_KEY: "ssh-ed25519 AAAA"},
    )
    entry.add_to_hass(hass)
    tls.certificate = NEW_CERTIFICATE
    gateway.set("Account/GetUUID", f"<return>{uuid}</return>")
    ssh_host_key.side_effect = [host_key]

    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: OTHER_HOST}
    )
    assert result["step_id"] == "identity"
    assert result["description_placeholders"] == {
        "host": OTHER_HOST,
        "certificate": ":".join(
            f"{byte:02X}" for byte in hashlib.sha256(NEW_CERTIFICATE).digest()
        ),
        "ssh_host_key": displayed_host_key,
    }
    assert not gateway.requests("User/Login")

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    assert result["reason"] == "reconfigure_successful"
    assert entry.data == {
        **ENTRY_DATA,
        CONF_HOST: OTHER_HOST,
        CONF_CERTIFICATE_FINGERPRINT: NEW_CERTIFICATE_FINGERPRINT,
        **recorded_host_key,
    }


async def test_reconfigure_restored_password(
    hass: HomeAssistant, gateway: FakeGateway, mock_config_entry: MockConfigEntry
) -> None:
    """Test that the password restored on the gateway replaces the stored one."""
    mock_config_entry.add_to_hass(hass)
    gateway.set("User/Login", ["", "", f"<return>{SESSION_KEY}</return>"])

    result = await mock_config_entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: OTHER_HOST}
    )
    assert result["step_id"] == "reauth_confirm"
    assert result["description_placeholders"] == {
        "host": OTHER_HOST,
        "user": USER_NAME,
    }
    assert result["errors"] == {}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: "wrong"}
    )
    assert result["step_id"] == "reauth_confirm"
    assert result["errors"] == {"base": "invalid_auth"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: "restored"}
    )

    assert result["reason"] == "reconfigure_successful"
    assert "<password>restored</password>" in gateway.requests("User/Login")[-1]
    assert mock_config_entry.data == ENTRY_DATA | {
        CONF_HOST: OTHER_HOST,
        CONF_PASSWORD: "restored",
    }


async def test_reconfigure_alarm_password_refused(
    hass: HomeAssistant, gateway: FakeGateway, mock_config_entry: MockConfigEntry
) -> None:
    """Test that a password refused at the alarm step is asked for again."""
    mock_config_entry.add_to_hass(hass)
    gateway.set(ALARM_DEVICES, await async_load_fixture(hass, "devices_alarm.xml"))
    gateway.set(ACCESS_LEVEL, [HTTPStatus.FORBIDDEN, "<return>USER</return>"])
    session = f"<return>{SESSION_KEY}</return>"
    gateway.set("User/Login", [session, "", session])

    result = await mock_config_entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: HOST}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ALARM_CODE: ALARM_CODE}
    )
    assert result["step_id"] == "reauth_confirm"
    assert result["errors"] == {"base": "invalid_auth"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: "restored"}
    )
    assert result["step_id"] == "alarm_code"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ALARM_CODE: ALARM_CODE}
    )

    assert result["reason"] == "reconfigure_successful"
    assert mock_config_entry.data == ENTRY_DATA | {
        CONF_ALARM_CODE: ALARM_CODE,
        CONF_PASSWORD: "restored",
    }


async def test_reconfigure_certificate_changed_after_display(
    hass: HomeAssistant,
    gateway: FakeGateway,
    tls: FakeTLS,
    ssh_host_key: AsyncMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test that the password is only sent to the gateway whose identity was shown."""
    mock_config_entry.add_to_hass(hass)
    tls.certificate = NEW_CERTIFICATE

    result = await mock_config_entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: OTHER_HOST}
    )
    assert result["step_id"] == "identity"
    tls.certificate = b"third certificate"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {"base": "cannot_connect"}
    assert not gateway.requests("User/Login")


async def test_reconfigure_host_corrected(
    hass: HomeAssistant, gateway: FakeGateway, tls: FakeTLS, ssh_host_key: AsyncMock
) -> None:
    """Test that nothing is kept from the identity of a host entered by mistake."""
    data = ENTRY_DATA | {CONF_SSH_HOST_KEY: "ssh-ed25519 AAAA"}
    entry = MockConfigEntry(domain=DOMAIN, unique_id=f"{UUID}:{SITE_KEY}", data=data)
    entry.add_to_hass(hass)
    tls.certificate = NEW_CERTIFICATE
    gateway.set(f"{OTHER_HOST}/User/Login", ClientError())

    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: OTHER_HOST}
    )
    assert result["step_id"] == "identity"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "reconfigure"
    tls.certificate = CERTIFICATE
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: HOST}
    )

    assert result["reason"] == "reconfigure_successful"
    assert entry.data == data


async def test_reconfigure_without_alarm_panel(
    hass: HomeAssistant, gateway: FakeGateway, mock_config_entry: MockConfigEntry
) -> None:
    """Test a pasted address on a site without alarm panel: only its host is kept."""
    mock_config_entry.add_to_hass(hass)

    result = await mock_config_entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: f"https://{OTHER_HOST}:8443/"}
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert mock_config_entry.data == ENTRY_DATA | {CONF_HOST: OTHER_HOST}


@pytest.mark.parametrize(
    ("key", "response", "error", "placeholders"),
    [
        pytest.param(
            "Account/GetUUID",
            ClientError(),
            "cannot_connect",
            {"host": OTHER_HOST},
            id="gateway",
        ),
        pytest.param(
            "User/GetNameList",
            TimeoutError(),
            "request_timeout",
            {
                "host": OTHER_HOST,
                "request": "User/GetNameList",
                "timeout": f"{LD_REQUEST_TIMEOUT_S:g}",
            },
            id="users",
        ),
        pytest.param(
            "User/Login",
            HTTPStatus.BAD_GATEWAY,
            "invalid_response",
            {"host": OTHER_HOST, "request": "User/Login"},
            id="login",
        ),
    ],
)
async def test_reconfigure_errors(
    hass: HomeAssistant,
    gateway: FakeGateway,
    mock_config_entry: MockConfigEntry,
    key: str,
    response: HTTPStatus | Exception,
    error: str,
    placeholders: dict[str, str],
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
    assert result["description_placeholders"] == placeholders
    assert (
        get_schema_suggested_value(result["data_schema"].schema, CONF_HOST)
        == OTHER_HOST
    )

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: HOST}
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"


@pytest.mark.parametrize(
    ("key", "response"),
    [
        pytest.param(
            "Site/GetNameList",
            f"<return><site_key>{OTHER_SITE_KEY}</site_key><label>Office</label></return>",
            id="other site",
        ),
        pytest.param("User/GetNameList", OTHER_USER, id="other user"),
    ],
)
async def test_reconfigure_other_installation(
    hass: HomeAssistant,
    gateway: FakeGateway,
    mock_config_entry: MockConfigEntry,
    key: str,
    response: str,
) -> None:
    """Test the abort on a gateway without the site and the user of the entry."""
    mock_config_entry.add_to_hass(hass)
    gateway.set(f"{OTHER_HOST}/{key}", response)

    result = await mock_config_entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: OTHER_HOST}
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "unique_id_mismatch"
    assert mock_config_entry.data == ENTRY_DATA
    assert not gateway.requests("User/Login")


async def test_reconfigure_gateway_of_other_entry(
    hass: HomeAssistant, gateway: FakeGateway, mock_config_entry: MockConfigEntry
) -> None:
    """Test the abort when another entry already holds the site of the new gateway."""
    mock_config_entry.add_to_hass(hass)
    MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"{NEW_UUID}:{SITE_KEY}",
        data=ENTRY_DATA | {CONF_HOST: OTHER_HOST, CONF_UUID: NEW_UUID},
    ).add_to_hass(hass)
    gateway.set("Account/GetUUID", f"<return>{NEW_UUID}</return>")

    result = await mock_config_entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: OTHER_HOST}
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "site_in_use"
    assert mock_config_entry.data == ENTRY_DATA
