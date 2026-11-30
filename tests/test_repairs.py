"""Tests for the Lifedomus repair flows."""

from collections.abc import Generator
import hashlib
from unittest.mock import AsyncMock, patch

import asyncssh
from custom_components.lifedomus.const import (
    CONF_CERTIFICATE_FINGERPRINT,
    CONF_SSH_HOST_KEY,
    DOMAIN,
)
import pytest
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.components.repairs import (
    process_repair_fix_flow,
    start_repair_fix_flow,
)
from pytest_homeassistant.typing import ClientSessionGenerator

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component

from .conftest import ENTRY_DATA, HOST, FakeGateway, FakeTLS

NEW_CERTIFICATE = b"reset gateway certificate"
NEW_HOST_KEY = asyncssh.generate_private_key("ssh-ed25519").convert_to_public()
OLD_HOST_KEY = (
    asyncssh.generate_private_key("ssh-ed25519").export_public_key().decode().strip()
)


@pytest.fixture(name="ssh_host_key")
def ssh_host_key_fixture() -> Generator[AsyncMock]:
    """Return the SSH host key read by the repair flow."""
    with patch(
        "custom_components.lifedomus.repairs.asyncssh.get_server_host_key",
        return_value=NEW_HOST_KEY,
    ) as mock_get_key:
        yield mock_get_key


@pytest.fixture(name="entry")
async def entry_fixture(
    hass: HomeAssistant, gateway: FakeGateway, tls: FakeTLS
) -> MockConfigEntry:
    """Return an entry whose gateway presents a new certificate."""
    gateway.load_devices()
    entry = MockConfigEntry(
        domain=DOMAIN, data=ENTRY_DATA | {CONF_SSH_HOST_KEY: OLD_HOST_KEY}
    )
    entry.add_to_hass(hass)
    tls.certificate = NEW_CERTIFICATE
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert await async_setup_component(hass, "repairs", {})
    return entry


async def _async_start_fix_flow(
    hass_client: ClientSessionGenerator, entry: MockConfigEntry
) -> dict:
    """Start the repair flow of the identity issue of the entry."""
    return await start_repair_fix_flow(
        await hass_client(), DOMAIN, f"identity_changed_{entry.entry_id}"
    )


@pytest.mark.parametrize(
    ("host_key", "displayed_host_key", "recorded_host_key"),
    [
        (
            NEW_HOST_KEY,
            NEW_HOST_KEY.get_fingerprint(),
            NEW_HOST_KEY.export_public_key().decode().strip(),
        ),
        (OSError("Connection refused"), "—", None),
    ],
)
async def test_accept_new_identity(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    issue_registry: ir.IssueRegistry,
    ssh_host_key: AsyncMock,
    entry: MockConfigEntry,
    host_key: asyncssh.SSHKey | OSError,
    displayed_host_key: str,
    recorded_host_key: str | None,
) -> None:
    """Test that the confirmed identity is recorded and the entry reloaded.

    An unreadable SSH host key is dropped, to be recorded by the push monitor.
    """
    ssh_host_key.side_effect = [host_key]

    result = await _async_start_fix_flow(hass_client, entry)

    assert result["step_id"] == "confirm"
    assert result["description_placeholders"] == {
        "host": HOST,
        "certificate": ":".join(
            f"{byte:02X}" for byte in hashlib.sha256(NEW_CERTIFICATE).digest()
        ),
        "ssh_host_key": displayed_host_key,
    }

    result = await process_repair_fix_flow(await hass_client(), result["flow_id"])
    await hass.async_block_till_done()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert (
        entry.data[CONF_CERTIFICATE_FINGERPRINT]
        == hashlib.sha256(NEW_CERTIFICATE).hexdigest()
    )
    assert entry.data.get(CONF_SSH_HOST_KEY) == recorded_host_key
    assert entry.state is ConfigEntryState.LOADED
    assert not issue_registry.async_get_issue(
        DOMAIN, f"identity_changed_{entry.entry_id}"
    )


async def test_identity_unreadable(
    hass_client: ClientSessionGenerator,
    tls: FakeTLS,
    ssh_host_key: AsyncMock,
    entry: MockConfigEntry,
) -> None:
    """Test that the flow aborts while the gateway cannot be reached."""
    tls.error = OSError("Connection refused")

    result = await _async_start_fix_flow(hass_client, entry)

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "cannot_connect"
    assert entry.state is ConfigEntryState.SETUP_ERROR
