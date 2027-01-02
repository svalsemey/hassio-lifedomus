"""Tests for the reauthentication of a Lifedomus entry."""

from unittest.mock import AsyncMock

from aiohttp import ClientError
from custom_components.lifedomus.const import CONF_PASSWORD, DOMAIN
import pytest
from pytest_homeassistant.common import MockConfigEntry

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir

from .conftest import (
    HOST,
    NEW_CERTIFICATE,
    OTHER_USER,
    SITE_LABEL,
    USER_NAME,
    FakeGateway,
    FakeTLS,
)

pytestmark = pytest.mark.usefixtures("mock_setup_entry")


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
    assert result["description_placeholders"] == {
        "host": HOST,
        "name": SITE_LABEL,
        "user": USER_NAME,
    }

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


async def test_reauth_user_unknown(
    hass: HomeAssistant, gateway: FakeGateway, mock_config_entry: MockConfigEntry
) -> None:
    """Test that the user is named once the gateway gives its users, after the login."""
    mock_config_entry.add_to_hass(hass)
    gateway.set(
        "User/GetNameList",
        [ClientError(), ClientError(), gateway.responses["User/GetNameList"]],
    )
    gateway.set("User/Login", [TimeoutError(), "", "", gateway.responses["User/Login"]])

    result = await mock_config_entry.start_reauth_flow(hass)
    assert result["errors"] == {"base": "cannot_connect"}
    assert result["description_placeholders"]["user"] == "?"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: "wrong"}
    )
    assert result["errors"] == {"base": "request_timeout"}
    assert result["description_placeholders"]["request"] == "User/Login"
    assert len(gateway.requests("User/GetNameList")) == 1

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: "wrong"}
    )
    assert result["errors"] == {"base": "invalid_auth"}
    assert result["description_placeholders"]["user"] == "?"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: "wrong"}
    )
    assert result["errors"] == {"base": "invalid_auth"}
    assert result["description_placeholders"]["user"] == USER_NAME

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: "new-secret"}
    )
    await hass.async_block_till_done()
    assert result["reason"] == "reauth_successful"
    assert mock_config_entry.data[CONF_PASSWORD] == "new-secret"


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(TimeoutError(), id="no answer"),
        pytest.param(OTHER_USER, id="user not listed"),
    ],
)
async def test_reauth_without_user_name(
    hass: HomeAssistant,
    gateway: FakeGateway,
    mock_config_entry: MockConfigEntry,
    response: str | Exception,
) -> None:
    """Test that an accepted password is saved even if the user cannot be named."""
    mock_config_entry.add_to_hass(hass)
    gateway.set("User/GetNameList", response)

    result = await mock_config_entry.start_reauth_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: "new-secret"}
    )
    await hass.async_block_till_done()

    assert result["reason"] == "reauth_successful"
    assert mock_config_entry.data[CONF_PASSWORD] == "new-secret"


async def test_reauth_identity_changed(
    hass: HomeAssistant,
    gateway: FakeGateway,
    tls: FakeTLS,
    mock_config_entry: MockConfigEntry,
    issue_registry: ir.IssueRegistry,
) -> None:
    """Test that the new password is not sent to another gateway, left to the repair."""
    mock_config_entry.add_to_hass(hass)
    tls.certificate = NEW_CERTIFICATE

    result = await mock_config_entry.start_reauth_flow(hass)
    assert result["errors"] == {"base": "identity_changed"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: "new password"}
    )

    assert result["step_id"] == "reauth_confirm"
    assert result["errors"] == {"base": "identity_changed"}
    assert result["description_placeholders"]["host"] == HOST
    assert not gateway.requests("User/Login")
    assert issue_registry.async_get_issue(
        DOMAIN, f"identity_changed_{mock_config_entry.entry_id}"
    )
