"""Tests for the Lifedomus repair flows."""

import asyncio
from collections.abc import Generator
import hashlib
from unittest.mock import AsyncMock, patch

from aiohttp import ClientError
import asyncssh
from custom_components.lifedomus.const import (
    CONF_CERTIFICATE_FINGERPRINT,
    CONF_HOST,
    CONF_SSH_HOST_KEY,
    CONF_UUID,
    DOMAIN,
    LD_MONITOR_SSH_PORT,
)
from custom_components.lifedomus.repairs import (
    LifedomusIdentityIssue,
    async_create_identity_issue,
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

from .conftest import (
    CERTIFICATE,
    CERTIFICATE_FINGERPRINT,
    ENTRY_DATA,
    HOST,
    NEW_CERTIFICATE,
    NEW_CERTIFICATE_FINGERPRINT,
    NEW_UUID,
    OTHER_HOST,
    OTHER_USER,
    SITE_KEY,
    UUID,
    FakeGateway,
    FakeTLS,
)

NEW_HOST_KEY = asyncssh.generate_private_key("ssh-ed25519").convert_to_public()
NEW_HOST_KEY_TEXT = NEW_HOST_KEY.export_public_key().decode().strip()
OLD_HOST_KEY_TEXT = (
    asyncssh.generate_private_key("ssh-ed25519").export_public_key().decode().strip()
)


@pytest.fixture(name="ssh_host_key", autouse=True)
def ssh_host_key_fixture() -> Generator[AsyncMock]:
    """Return the SSH host key read by the repair flow."""
    with patch(
        "custom_components.lifedomus.repairs.asyncssh.get_server_host_key",
        return_value=NEW_HOST_KEY,
    ) as mock_get_key:
        yield mock_get_key


@pytest.fixture(name="entry")
async def entry_fixture(hass: HomeAssistant, gateway: FakeGateway) -> MockConfigEntry:
    """Return the loaded entry of a gateway whose SSH host key is recorded."""
    gateway.load_devices()
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"{UUID}:{SITE_KEY}",
        data=ENTRY_DATA | {CONF_SSH_HOST_KEY: OLD_HOST_KEY_TEXT},
    )
    entry.add_to_hass(hass)
    assert await async_setup_component(hass, "repairs", {})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _async_present_new_certificate(
    hass: HomeAssistant, tls: FakeTLS, entry: MockConfigEntry
) -> None:
    """Reload the entry of a gateway that now presents another certificate."""
    tls.certificate = NEW_CERTIFICATE
    await hass.config_entries.async_reload(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def _async_start_fix_flow(
    hass_client: ClientSessionGenerator,
    entry: MockConfigEntry,
    issue: LifedomusIdentityIssue,
) -> dict:
    """Start the repair flow of an identity issue of the entry."""
    return await start_repair_fix_flow(
        await hass_client(), DOMAIN, f"{issue}_{entry.entry_id}"
    )


@pytest.mark.parametrize(
    "uuid",
    [
        pytest.param(UUID, id="reset gateway"),
        pytest.param(NEW_UUID, id="replaced gateway"),
    ],
)
@pytest.mark.parametrize(
    ("host_key", "displayed_host_key", "recorded_host_key"),
    [
        pytest.param(
            NEW_HOST_KEY,
            NEW_HOST_KEY.get_fingerprint(),
            NEW_HOST_KEY_TEXT,
            id="ssh key",
        ),
        # An unreadable SSH host key is dropped, to be recorded by the monitor.
        pytest.param(OSError("Connection refused"), "—", None, id="unreachable"),
        pytest.param(asyncssh.ConnectionLost(""), "—", None, id="interrupted"),
        pytest.param(None, "—", None, id="no ssh key"),
    ],
)
async def test_accept_certificate(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    issue_registry: ir.IssueRegistry,
    gateway: FakeGateway,
    tls: FakeTLS,
    ssh_host_key: AsyncMock,
    entry: MockConfigEntry,
    host_key: asyncssh.SSHKey | Exception | None,
    displayed_host_key: str,
    recorded_host_key: str | None,
    uuid: str,
) -> None:
    """Test that the confirmed identity is recorded and the entry reloaded."""
    gateway.set("Account/GetUUID", f"<return>{uuid}</return>")
    await _async_present_new_certificate(hass, tls, entry)
    ssh_host_key.side_effect = [host_key]
    logins = len(gateway.requests("User/Login"))

    result = await _async_start_fix_flow(
        hass_client, entry, LifedomusIdentityIssue.CERTIFICATE
    )

    assert result["step_id"] == "confirm"
    assert result["description_placeholders"] == {
        "host": HOST,
        "certificate": ":".join(
            f"{byte:02X}" for byte in hashlib.sha256(NEW_CERTIFICATE).digest()
        ),
        "ssh_host_key": displayed_host_key,
    }
    ssh_host_key.assert_awaited_once_with(HOST, LD_MONITOR_SSH_PORT)
    assert len(gateway.requests("User/Login")) == logins

    result = await process_repair_fix_flow(await hass_client(), result["flow_id"])
    await hass.async_block_till_done()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data[CONF_UUID] == uuid
    assert entry.data[CONF_CERTIFICATE_FINGERPRINT] == NEW_CERTIFICATE_FINGERPRINT
    assert entry.data.get(CONF_SSH_HOST_KEY) == recorded_host_key
    assert not issue_registry.issues


@pytest.mark.parametrize(
    ("key", "response", "reason"),
    [
        pytest.param(
            "Site/GetNameList",
            ClientError(),
            "cannot_connect",
            id="error",
        ),
        pytest.param("Site/GetNameList", "", "other_installation", id="no site"),
        pytest.param(
            "User/GetNameList", OTHER_USER, "other_installation", id="other user"
        ),
    ],
)
async def test_certificate_refused(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    gateway: FakeGateway,
    tls: FakeTLS,
    entry: MockConfigEntry,
    key: str,
    response: str | Exception,
    reason: str,
) -> None:
    """Test the abort on a gateway without the site and the user of the entry."""
    await _async_present_new_certificate(hass, tls, entry)
    gateway.set(key, response)

    result = await _async_start_fix_flow(
        hass_client, entry, LifedomusIdentityIssue.CERTIFICATE
    )

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == reason
    assert entry.data[CONF_CERTIFICATE_FINGERPRINT] == CERTIFICATE_FINGERPRINT


async def test_certificate_unreadable(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    tls: FakeTLS,
    entry: MockConfigEntry,
) -> None:
    """Test the abort while the gateway cannot be reached."""
    await _async_present_new_certificate(hass, tls, entry)
    tls.error = OSError("Connection refused")

    result = await _async_start_fix_flow(
        hass_client, entry, LifedomusIdentityIssue.CERTIFICATE
    )

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "cannot_connect"


async def test_accept_ssh_host_key(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    issue_registry: ir.IssueRegistry,
    tls: FakeTLS,
    entry: MockConfigEntry,
) -> None:
    """Test that accepting an SSH host key never accepts another certificate."""
    async_create_identity_issue(hass, entry, LifedomusIdentityIssue.SSH_HOST_KEY)
    tls.certificate = NEW_CERTIFICATE

    result = await _async_start_fix_flow(
        hass_client, entry, LifedomusIdentityIssue.SSH_HOST_KEY
    )
    assert result["step_id"] == "confirm"
    assert (
        result["description_placeholders"]["ssh_host_key"]
        == NEW_HOST_KEY.get_fingerprint()
    )
    result = await process_repair_fix_flow(await hass_client(), result["flow_id"])
    await hass.async_block_till_done()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.data == ENTRY_DATA | {CONF_SSH_HOST_KEY: NEW_HOST_KEY_TEXT}
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert [issue.translation_key for issue in issue_registry.issues.values()] == [
        "identity_changed"
    ]


@pytest.mark.parametrize("issue", list(LifedomusIdentityIssue))
async def test_recorded_identity_back(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    issue_registry: ir.IssueRegistry,
    gateway: FakeGateway,
    ssh_host_key: AsyncMock,
    entry: MockConfigEntry,
    issue: LifedomusIdentityIssue,
) -> None:
    """Test that nothing is to accept once the recorded identity is back."""
    async_create_identity_issue(hass, entry, issue)
    ssh_host_key.return_value = asyncssh.import_public_key(OLD_HOST_KEY_TEXT)
    data = entry.data
    logins = len(gateway.requests("User/Login"))

    result = await _async_start_fix_flow(hass_client, entry, issue)
    await hass.async_block_till_done()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.data == data
    assert entry.state is ConfigEntryState.LOADED
    assert len(gateway.requests("User/Login")) == logins + 1
    assert not issue_registry.issues


async def test_entry_moved_while_confirming(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    tls: FakeTLS,
    entry: MockConfigEntry,
) -> None:
    """Test that the identity shown is not recorded for another address."""
    await _async_present_new_certificate(hass, tls, entry)
    result = await _async_start_fix_flow(
        hass_client, entry, LifedomusIdentityIssue.CERTIFICATE
    )
    assert result["description_placeholders"]["host"] == HOST

    # The recorded gateway is found at another address.
    moved = {**entry.data, CONF_HOST: OTHER_HOST}
    hass.config_entries.async_update_entry(entry, data=moved)
    tls.certificate = CERTIFICATE
    result = await process_repair_fix_flow(await hass_client(), result["flow_id"])
    await hass.async_block_till_done()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.data == moved
    assert entry.state is ConfigEntryState.LOADED


async def test_gateway_back_while_confirming(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    tls: FakeTLS,
    entry: MockConfigEntry,
) -> None:
    """Test that the identity shown is not recorded once the gateway is back."""
    data = entry.data
    await _async_present_new_certificate(hass, tls, entry)
    result = await _async_start_fix_flow(
        hass_client, entry, LifedomusIdentityIssue.CERTIFICATE
    )
    assert result["step_id"] == "confirm"

    tls.certificate = CERTIFICATE
    await hass.config_entries.async_reload(entry.entry_id)
    result = await process_repair_fix_flow(await hass_client(), result["flow_id"])
    await hass.async_block_till_done()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.data == data
    assert entry.state is ConfigEntryState.LOADED


async def test_ssh_host_key_timeout(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    ssh_host_key: AsyncMock,
    entry: MockConfigEntry,
) -> None:
    """Test the abort when the SSH server of the gateway never answers."""
    async_create_identity_issue(hass, entry, LifedomusIdentityIssue.SSH_HOST_KEY)

    async def never_answer(*_: str | int) -> None:
        """Wait for an answer that never comes."""
        await asyncio.Event().wait()

    ssh_host_key.side_effect = never_answer

    with patch("custom_components.lifedomus.repairs.LD_REQUEST_TIMEOUT_S", 0):
        result = await _async_start_fix_flow(
            hass_client, entry, LifedomusIdentityIssue.SSH_HOST_KEY
        )

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "cannot_connect"
    assert entry.data[CONF_SSH_HOST_KEY] == OLD_HOST_KEY_TEXT
