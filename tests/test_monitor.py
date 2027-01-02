"""Tests for the Lifedomus push monitor."""

import asyncio
from collections.abc import Generator
from datetime import timedelta
from http import HTTPStatus
import logging
import re
from typing import Any
from unittest.mock import patch

from aiohttp import ClientError, ClientPayloadError
import asyncssh
from custom_components.lifedomus.alarm import ALARM_BOOL_STATES
from custom_components.lifedomus.const import (
    CONF_SSH_HOST_KEY,
    DOMAIN,
    LD_MONITOR_SSH_PORT,
    LD_MONITOR_SSH_USER,
    LD_MONITOR_TUNNEL_PORT,
    LD_POLL_INTERVAL_S,
    LdDeviceCategory,
)
from custom_components.lifedomus.monitor import (
    NOTIFICATION_FRAME_MAX_CHARS,
    NOTIFICATION_FRAMES_PER_KIND,
    NOTIFICATION_MAX_KINDS,
    REFRESH_COOLDOWN_S,
    RX_MAX_BUFFER_BYTES,
)
from defusedxml import EntitiesForbidden
from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_load_fixture,
)
from pytest_homeassistant.components.diagnostics import get_diagnostics_for_config_entry
from pytest_homeassistant.typing import ClientSessionGenerator

from homeassistant.components.light import DOMAIN as LIGHT_DOMAIN
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    ATTR_ENTITY_ID,
    SERVICE_TURN_ON,
    STATE_OFF,
    STATE_ON,
    Platform,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .conftest import (
    ALARM_DEVICE_KEY,
    ENTRY_DATA,
    HOST,
    BrokenBody,
    FakeGateway,
    GatewayResponse,
)

DEVICE_STATE = "Mobile/GetDeviceState"
ACTION = "CoreServices/ExecuteOneAction"
LAUNDRY = "DEVC_00000000000000000000000000000000401"
GARDEN = "DEVC_00000000000000000000000000000000402"
KITCHEN = "DEVC_00000000000000000000000000000000403"
STUDIO = "DEVC_00000000000000000000000000000000404"
LED_STRIP = "DEVC_00000000000000000000000000000000405"
CLIMATE = "DEVC_00000000000000000000000000000000201"
COVER = "DEVC_00000000000000000000000000000000301"
DETECTOR = "DEVC_00000000000000000000000000000000801"
ENERGY = "DEVC_00000000000000000000000000000000601"
VARIABLE_VALUE = "State/GetNewValue"
UPTIME_KEY = "CLSID-SYSTEM-NB-OF-MIN-SINCE-START-UP"


class FakeSSHChannel:
    """Direct TCP channel of the SSH tunnel, fed by the tests."""

    def __init__(self) -> None:
        """Initialize an empty channel."""
        self._chunks: asyncio.Queue[bytes] = asyncio.Queue()
        self._reading = False

    def feed(self, *chunks: bytes) -> None:
        """Queue chunks for the reader; an empty chunk closes the channel."""
        for chunk in chunks:
            self._chunks.put_nowait(chunk)

    async def read(self, _size: int) -> bytes:
        """Return the next queued chunk, the previous one being then processed."""
        if self._reading:
            self._chunks.task_done()
        self._reading = True
        return await self._chunks.get()

    async def processed(self) -> None:
        """Wait until every queued chunk is processed."""
        await self._chunks.join()


class FakeSSHConnection:
    """SSH connection to the gateway."""

    def __init__(self, open_error: Exception | None, host_key: asyncssh.SSHKey) -> None:
        """Initialize the connection and its channel."""
        self.channel = FakeSSHChannel()
        self.open_error = open_error
        self.host_key = host_key
        self.opened: tuple[str, int] | None = None
        self.closed = False

    def get_server_host_key(self) -> asyncssh.SSHKey:
        """Return the host key presented by the gateway."""
        return self.host_key

    async def open_connection(
        self, host: str, port: int, *, encoding: None
    ) -> tuple[FakeSSHChannel, FakeSSHChannel]:
        """Open the direct channel to the push service."""
        if self.open_error is not None:
            raise self.open_error
        self.opened = (host, port)
        return self.channel, self.channel

    def close(self) -> None:
        """Close the connection."""
        self.closed = True

    async def wait_closed(self) -> None:
        """Wait for the connection to close."""


class FakeSSH:
    """SSH client replacing asyncssh.connect."""

    def __init__(self) -> None:
        """Initialize the client without connection."""
        self.connections: list[FakeSSHConnection] = []
        self.connect_errors: list[Exception] = []
        self.open_error: Exception | None = None
        self.connect_args: tuple[str, dict[str, Any]] | None = None
        self.host_key = asyncssh.generate_private_key("ssh-ed25519").convert_to_public()

    @property
    def host_key_text(self) -> str:
        """Return the host key of the gateway in OpenSSH format."""
        return self.host_key.export_public_key().decode().strip()

    async def connect(self, host: str, **kwargs: Any) -> FakeSSHConnection:
        """Return a new connection, or raise the next queued error.

        Unless known_hosts is None, the host key must be trusted by it, as
        matched by asyncssh itself.
        """
        self.connect_args = (host, kwargs)
        if self.connect_errors:
            raise self.connect_errors.pop(0)
        if (known_hosts := kwargs["known_hosts"]) is not None and (
            self.host_key
            not in asyncssh.match_known_hosts(known_hosts, host, host, kwargs["port"])[
                0
            ]
        ):
            raise asyncssh.HostKeyNotVerifiable("Host key is not trusted")
        self.connections.append(FakeSSHConnection(self.open_error, self.host_key))
        return self.connections[-1]

    @property
    def channel(self) -> FakeSSHChannel:
        """Return the channel of the last connection."""
        return self.connections[-1].channel


@pytest.fixture
def platforms() -> list[Platform]:
    """Set up the platforms observed by the monitor tests."""
    return [Platform.LIGHT, Platform.SENSOR]


@pytest.fixture(name="ssh", autouse=True)
def ssh_fixture(gateway: FakeGateway) -> Generator[FakeSSH]:
    """Serve a monitoring key and simulate the SSH tunnel of the gateway."""
    gateway.set(
        "SecureConnect",
        asyncssh.generate_private_key("ssh-ed25519").export_private_key(),
    )
    fake = FakeSSH()
    with patch("custom_components.lifedomus.monitor.asyncssh.connect", fake.connect):
        yield fake


def _state(device_key: str, clsid: str = "CLSID-STATE-LIGHT", extra: str = "") -> bytes:
    """Return a state change notification."""
    return f'<State clsid="{clsid}" device_key="{device_key}"{extra}/>'.encode()


def _variable_notification(variable_key: str) -> bytes:
    """Return a system variable change notification."""
    return (
        f'<State clsid="CLSID-STATE-VALUE" system_variable_key="{variable_key}"/>'
    ).encode()


def _refreshed(gateway: FakeGateway) -> list[str]:
    """Return the keys of the devices refreshed through GetDeviceState."""
    return [
        re.search(r"<device_key>([^<]+)</device_key>", payload).group(1)
        for payload in gateway.requests(DEVICE_STATE)
    ]


def _light_polls(gateway: FakeGateway) -> int:
    """Return the number of polls of the light category."""
    return sum(
        LdDeviceCategory.ACTUATOR_LIGHT in request
        for request in gateway.requests("Mobile/GetDevicesFromCatg")
    )


async def _async_turn_on_laundry(hass: HomeAssistant) -> None:
    """Turn on the laundry light."""
    await hass.services.async_call(
        LIGHT_DOMAIN,
        SERVICE_TURN_ON,
        {ATTR_ENTITY_ID: "light.laundry_laundry"},
        blocking=True,
    )


async def _async_cooldown(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """Let the refresh cooldown of the monitor elapse."""
    freezer.tick(timedelta(seconds=REFRESH_COOLDOWN_S))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def _async_backoff(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: float = 2
) -> None:
    """Let the reconnection delay of the monitor elapse, the shortest one by default."""
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


@pytest.mark.usefixtures("init_integration")
async def test_tunnel(ssh: FakeSSH) -> None:
    """Test the SSH connection and the direct channel to the push service."""
    host, kwargs = ssh.connect_args
    assert host == HOST
    assert kwargs["port"] == LD_MONITOR_SSH_PORT
    assert kwargs["username"] == LD_MONITOR_SSH_USER
    assert len(kwargs["client_keys"]) == 1
    assert ssh.connections[0].opened == (LD_MONITOR_SSH_USER, LD_MONITOR_TUNNEL_PORT)


async def test_host_key_recorded(
    hass: HomeAssistant,
    ssh: FakeSSH,
    freezer: FrozenDateTimeFactory,
    init_integration: MockConfigEntry,
) -> None:
    """Test that the first host key is recorded, then required on reconnection.

    Host key algorithms stay the default ones, so that a recorded key of
    another type does not turn a changed key into a key exchange failure.
    """
    assert ssh.connect_args[1]["known_hosts"] is None
    assert init_integration.data[CONF_SSH_HOST_KEY] == ssh.host_key_text

    ssh.channel.feed(b"")
    await hass.async_block_till_done()
    await _async_backoff(hass, freezer)

    assert ssh.connect_args[1]["known_hosts"] is not None
    assert ssh.connect_args[1]["server_host_key_algs"] == "default"
    assert len(ssh.connections) == 2


async def test_host_key_changed(
    hass: HomeAssistant,
    gateway: FakeGateway,
    ssh: FakeSSH,
    freezer: FrozenDateTimeFactory,
    issue_registry: ir.IssueRegistry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test that another host key is refused until the recorded one is back."""
    gateway.load_devices()
    entry = MockConfigEntry(
        domain=DOMAIN, data=ENTRY_DATA | {CONF_SSH_HOST_KEY: ssh.host_key_text}
    )
    entry.add_to_hass(hass)
    issue_id = f"ssh_host_key_changed_{entry.entry_id}"
    recorded_host_key = ssh.host_key
    ssh.host_key = asyncssh.generate_private_key("ssh-ed25519").convert_to_public()

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert not ssh.connections
    issue = issue_registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.is_fixable
    assert issue.translation_key == "ssh_host_key_changed"
    assert caplog.text.count("No push updates from") == 1

    ssh.host_key = recorded_host_key
    await _async_backoff(hass, freezer)

    assert len(ssh.connections) == 1
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None


async def test_device_notification(
    hass: HomeAssistant,
    gateway: FakeGateway,
    ssh: FakeSSH,
    init_integration: MockConfigEntry,
) -> None:
    """Test that a state notification refreshes the device."""
    laundry = (
        (await async_load_fixture(hass, "devices_light.xml"))
        .split("<device>")[1]
        .split("</device>")[0]
    )
    gateway.set(
        DEVICE_STATE,
        "<return><device>"
        + laundry.replace("<value>false</value>", "<value>true</value>")
        + "</device></return>",
    )

    ssh.channel.feed(_state(LAUNDRY))
    await hass.async_block_till_done()

    assert hass.states.get("light.laundry_laundry").state == STATE_ON


async def test_burst_reads_final_state(
    hass: HomeAssistant,
    gateway: FakeGateway,
    ssh: FakeSSH,
    freezer: FrozenDateTimeFactory,
    init_integration: MockConfigEntry,
) -> None:
    """Test that a burst of notifications ends with a refresh of the final state."""
    laundry = (
        (await async_load_fixture(hass, "devices_light.xml"))
        .split("<device>")[1]
        .split("</device>")[0]
    )
    gateway.set(
        DEVICE_STATE,
        [
            f"<return><device>{laundry}</device></return>",
            "<return><device>"
            + laundry.replace("<value>false</value>", "<value>true</value>")
            + "</device></return>",
        ],
    )

    ssh.channel.feed(_state(LAUNDRY), _state(LAUNDRY), _state(LAUNDRY))
    await hass.async_block_till_done()

    assert _refreshed(gateway) == [LAUNDRY]
    assert hass.states.get("light.laundry_laundry").state == STATE_OFF

    await _async_cooldown(hass, freezer)

    assert _refreshed(gateway) == [LAUNDRY, LAUNDRY]
    assert hass.states.get("light.laundry_laundry").state == STATE_ON


@pytest.mark.parametrize(
    ("endpoint", "notification", "key"),
    [
        pytest.param(DEVICE_STATE, _state(LAUNDRY), LAUNDRY, id="device"),
        pytest.param(
            VARIABLE_VALUE,
            _variable_notification(UPTIME_KEY),
            UPTIME_KEY,
            id="variable",
        ),
    ],
)
async def test_notification_during_slow_refresh(
    hass: HomeAssistant,
    gateway: FakeGateway,
    ssh: FakeSSH,
    freezer: FrozenDateTimeFactory,
    init_integration: MockConfigEntry,
    endpoint: str,
    notification: bytes,
    key: str,
) -> None:
    """Test that a notification received during a refresh longer than the cooldown is not lost."""
    reads = len(gateway.requests(endpoint))
    gate = gateway.hold(endpoint)
    ssh.channel.feed(notification)
    await gate.reached.wait()
    ssh.channel.feed(notification)
    await ssh.channel.processed()
    freezer.tick(timedelta(seconds=REFRESH_COOLDOWN_S))
    async_fire_time_changed(hass)

    gate.set()
    await hass.async_block_till_done()
    assert len(gateway.requests(endpoint)) == reads + 1
    await _async_cooldown(hass, freezer)
    assert [key in read for read in gateway.requests(endpoint)][reads:] == [True, True]

    await _async_cooldown(hass, freezer)
    assert len(gateway.requests(endpoint)) == reads + 2


@pytest.mark.parametrize("iterations", range(4))
async def test_cooldown_over_with_refresh(
    hass: HomeAssistant,
    gateway: FakeGateway,
    ssh: FakeSSH,
    freezer: FrozenDateTimeFactory,
    init_integration: MockConfigEntry,
    iterations: int,
) -> None:
    """Test that a notification is not lost when the cooldown ends with the refresh.

    The cooldown started by the notification ends this number of iterations of the
    event loop after the answer of the gateway.
    """
    gateway.set(DEVICE_STATE, await async_load_fixture(hass, "devices_light.xml"))
    gate = gateway.hold(DEVICE_STATE)
    ssh.channel.feed(_state(LAUNDRY))
    await gate.reached.wait()
    ssh.channel.feed(_state(LAUNDRY))
    await ssh.channel.processed()
    # The next cooldown is longer, for the simulated time to end only this one.
    init_integration.runtime_data.monitor._refreshers[LAUNDRY].cooldown *= 10

    gate.set()
    for _ in range(iterations):
        await asyncio.sleep(0)
    freezer.tick(timedelta(seconds=REFRESH_COOLDOWN_S))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=REFRESH_COOLDOWN_S * 10))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert _refreshed(gateway) == [LAUNDRY, LAUNDRY]


async def test_notification_during_command(
    hass: HomeAssistant,
    gateway: FakeGateway,
    ssh: FakeSSH,
    freezer: FrozenDateTimeFactory,
    init_integration: MockConfigEntry,
) -> None:
    """Test that a device notified during a command is read once, at its end."""
    gateway.set(DEVICE_STATE, await async_load_fixture(hass, "devices_light.xml"))
    gate = gateway.hold(ACTION)
    command = hass.async_create_task(_async_turn_on_laundry(hass))
    await gate.reached.wait()

    ssh.channel.feed(_state(LAUNDRY))
    await ssh.channel.processed()
    for _ in range(3):
        freezer.tick(timedelta(seconds=REFRESH_COOLDOWN_S))
        async_fire_time_changed(hass)
        await asyncio.sleep(0)
    assert _refreshed(gateway) == []

    gate.set()
    await command
    for _ in range(3):
        await _async_cooldown(hass, freezer)

    assert _refreshed(gateway) == [LAUNDRY]


async def test_commands_during_slow_refresh(
    hass: HomeAssistant,
    gateway: FakeGateway,
    ssh: FakeSSH,
    freezer: FrozenDateTimeFactory,
    init_integration: MockConfigEntry,
) -> None:
    """Test that a device read before the end of commands is read again, once."""
    gateway.set(DEVICE_STATE, await async_load_fixture(hass, "devices_light.xml"))
    gate = gateway.hold(DEVICE_STATE)
    ssh.channel.feed(_state(LAUNDRY))
    await gate.reached.wait()
    for _ in range(3):
        await _async_turn_on_laundry(hass)
        freezer.tick(timedelta(seconds=REFRESH_COOLDOWN_S))
        async_fire_time_changed(hass)
    assert _refreshed(gateway) == [LAUNDRY]

    gate.set()
    await hass.async_block_till_done()
    for _ in range(3):
        await _async_cooldown(hass, freezer)

    assert _refreshed(gateway) == [LAUNDRY, LAUNDRY]


async def test_notifications_keep_polling(
    hass: HomeAssistant,
    gateway: FakeGateway,
    ssh: FakeSSH,
    freezer: FrozenDateTimeFactory,
    init_integration: MockConfigEntry,
) -> None:
    """Test that the notifications of a device do not postpone the poll of its category."""
    gateway.set(DEVICE_STATE, await async_load_fixture(hass, "devices_light.xml"))
    polls = _light_polls(gateway)

    for _ in range(4):
        freezer.tick(timedelta(seconds=LD_POLL_INTERVAL_S / 2))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        ssh.channel.feed(_state(LAUNDRY))
        await hass.async_block_till_done()

    assert len(_refreshed(gateway)) == 4
    assert _light_polls(gateway) == polls + 2


async def test_energy_notification(
    hass: HomeAssistant,
    gateway: FakeGateway,
    ssh: FakeSSH,
    init_integration: MockConfigEntry,
) -> None:
    """Test that a notification refreshes an energy meter and its totals."""
    gateway.set(DEVICE_STATE, await async_load_fixture(hass, "devices_energy.xml"))
    gateway.set(
        "Mobile/GetTotalDataValue",
        (await async_load_fixture(hass, "total_data.xml")).replace(
            "6.5062979E7", "6.5063000E7"
        ),
    )

    ssh.channel.feed(_state(ENERGY, "CLSID-STATE-VALUE"))
    await hass.async_block_till_done()

    assert hass.states.get("sensor.energy_manager").state == "65063000.0"


async def test_refresh_failure(
    hass: HomeAssistant,
    gateway: FakeGateway,
    ssh: FakeSSH,
    init_integration: MockConfigEntry,
) -> None:
    """Test that a device that cannot be refreshed keeps its state."""
    gateway.set(DEVICE_STATE, HTTPStatus.SERVICE_UNAVAILABLE)

    ssh.channel.feed(_state(LAUNDRY) + _state(ENERGY, "CLSID-STATE-VALUE"))
    await hass.async_block_till_done()

    assert hass.states.get("light.laundry_laundry").state == STATE_OFF
    assert hass.states.get("sensor.energy_manager").state == "65062979.0"


@pytest.mark.parametrize(
    "state_clsid",
    [*ALARM_BOOL_STATES, "CLSID-STATE-OPERATING-MODE", "CLSID-STATE-UNKNOWN"],
)
async def test_alarm_notification(
    hass: HomeAssistant,
    gateway: FakeGateway,
    ssh: FakeSSH,
    init_integration: MockConfigEntry,
    state_clsid: str,
) -> None:
    """Test that a notification of any state refreshes the alarm panel."""
    gateway.set(
        DEVICE_STATE,
        (await async_load_fixture(hass, "devices_alarm.xml")).replace(
            "<value>STOP</value>", "<value>FULL_ARMING</value>"
        ),
    )

    ssh.channel.feed(_state(ALARM_DEVICE_KEY, state_clsid))
    await hass.async_block_till_done()

    assert hass.states.get("sensor.alarm_panel_operating_mode").state == "full_arming"


async def test_system_variable_notification(
    hass: HomeAssistant,
    gateway: FakeGateway,
    ssh: FakeSSH,
    init_integration: MockConfigEntry,
) -> None:
    """Test that a notification refreshes the system variable it names, if shown."""
    reads = len(gateway.requests(VARIABLE_VALUE))
    gateway.set(
        f"{VARIABLE_VALUE}/{UPTIME_KEY}",
        "<return><type>NUMERIC</type><value>12400</value></return>",
    )

    # The entity of the year is disabled by default.
    ssh.channel.feed(_variable_notification("CLSID-SYSTEM-YEAR"))
    await hass.async_block_till_done()
    assert len(gateway.requests(VARIABLE_VALUE)) == reads

    ssh.channel.feed(_variable_notification(UPTIME_KEY))
    await hass.async_block_till_done()
    assert hass.states.get("sensor.lifedomus_uptime").state == "12400"
    assert len(gateway.requests(VARIABLE_VALUE)) == reads + 1


async def test_stream_framing(
    hass: HomeAssistant,
    gateway: FakeGateway,
    ssh: FakeSSH,
    init_integration: MockConfigEntry,
) -> None:
    """Test the framing of the notification stream and the filtering of frames."""
    ssh.channel.feed(
        # Leading noise and an XML declaration split across chunks.
        b'\x07\x1bnoise<?xml version="1.0"',
        b' encoding="UTF-8"?>',
        b"\n" + _state(LAUNDRY),
        # Keepalive.
        b"\x00",
        # A root element split inside its start tag.
        b'<State clsid="CLSID-STATE-POSITION-PERCENTAGE" device',
        f'_key="{GARDEN}"></State>\x00'.encode(),
        # Nested elements, processing instruction, comment and CDATA mentioning
        # the closing tag, with a split inside the comment.
        f'<State clsid="CLSID-STATE-LIGHT" device_key="{KITCHEN}"><?pi x?><!-- '.encode(),
        b'</State> --><![CDATA[</State>]]><State x="1"/><State y="2"></State></State>',
        # Ignored frames: malformed, other root, invalid or unknown device key.
        f'<State clsid="CLSID-STATE-LIGHT" device_key="{STUDIO}"><a></State>'.encode()
        + f'<Event clsid="CLSID-STATE-LIGHT" device_key="{STUDIO}"/>'.encode()
        + _state("DEVC_1")
        + _state("DEVC_00000000000000000000000000000000999"),
        # An XML declaration followed by a frame in the same chunk.
        b'<?xml version="1.0"?>\n' + _state(COVER),
        # Stray '<' characters that do not start a tag are skipped.
        b"<> < " + _state(DETECTOR),
        # A frame waiting for the rest of its content, then of an inner tag.
        f'<State clsid="CLSID-STATE-LIGHT" device_key="{CLIMATE}">text'.encode(),
        b"<inner",
        b"/></State>",
        # The stream goes on after the ignored frames.
        _state(LED_STRIP),
    )
    await hass.async_block_till_done()

    assert _refreshed(gateway) == [
        LAUNDRY,
        GARDEN,
        KITCHEN,
        COVER,
        DETECTOR,
        CLIMATE,
        LED_STRIP,
    ]


@pytest.mark.parametrize(
    "prefix",
    [
        pytest.param(b"<!-- <State> -->", id="comment"),
        pytest.param(b"<?pi x?>", id="processing instruction"),
        pytest.param(b"<!DOCTYPE State>", id="document type"),
        pytest.param(b'<!DOCTYPE State [<!ENTITY a "b">]>', id="entity declaration"),
        pytest.param(b"<![CDATA[<State>]]>", id="cdata"),
    ],
)
async def test_content_before_root(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    gateway: FakeGateway,
    ssh: FakeSSH,
    init_integration: MockConfigEntry,
    prefix: bytes,
) -> None:
    """Test that what may precede a root element does not hide the notifications.

    It is received in one piece, then split in the middle, and kept in the
    diagnostics both times.
    """
    ssh.channel.feed(
        prefix + _state(LAUNDRY),
        prefix[: len(prefix) // 2],
        prefix[len(prefix) // 2 :] + _state(GARDEN),
    )
    await hass.async_block_till_done()

    assert _refreshed(gateway) == [LAUNDRY, GARDEN]
    diagnostics = await _async_diagnostics(hass, hass_client, init_integration)
    assert diagnostics["monitor_notifications"]["discarded"]["skipped"]["count"] == 2


async def test_forbidden_xml(
    hass: HomeAssistant,
    gateway: FakeGateway,
    ssh: FakeSSH,
    init_integration: MockConfigEntry,
) -> None:
    """Test that a frame refused by the XML parser is ignored like a malformed one."""
    with patch(
        "custom_components.lifedomus.monitor.ET.fromstring",
        side_effect=EntitiesForbidden("a", "b", None, None, None, None),
    ):
        ssh.channel.feed(_state(LAUNDRY))
        await hass.async_block_till_done()
    ssh.channel.feed(_state(GARDEN))
    await hass.async_block_till_done()

    assert _refreshed(gateway) == [GARDEN]


async def test_large_frames(
    hass: HomeAssistant,
    gateway: FakeGateway,
    ssh: FakeSSH,
    init_integration: MockConfigEntry,
) -> None:
    """Test large frames and the bounded receive buffer."""
    ssh.channel.feed(
        _state(LAUNDRY),
        _state(GARDEN, extra=f' padding="{"x" * 5000}"'),
        # An unterminated frame larger than the buffer is dropped.
        b"<State " + b"x" * RX_MAX_BUFFER_BYTES,
        _state(KITCHEN),
    )
    await hass.async_block_till_done()

    assert _refreshed(gateway) == [LAUNDRY, GARDEN, KITCHEN]


async def _async_diagnostics(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    entry: MockConfigEntry,
) -> dict[str, Any]:
    """Return the config entry diagnostics."""
    return await get_diagnostics_for_config_entry(hass, hass_client, entry)


async def test_ignored_notifications(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    ssh: FakeSSH,
    init_integration: MockConfigEntry,
) -> None:
    """Test that ignored notifications are grouped per reason and kind, with their redacted raw frames."""
    unknown_device = "DEVC_00000000000000000000000000000000999"
    malformed = f'<State clsid="CLSID-STATE-LIGHT" device_key="{STUDIO}"><a></State>'
    other_root = f'<Event device_key="{STUDIO}" url="https://{HOST}/"/>'
    variable = (
        '<State clsid="CLSID-STATE-VALUE" system_variable_key="CLSID-SYSTEM-OTHER"/>'
    )
    ssh.channel.feed(
        malformed.encode(),
        other_root.encode(),
        variable.encode(),
        _state("DEVC_1"),
        _state(unknown_device),
        _state(unknown_device, "CLSID-STATE-VALUE"),
    )
    await hass.async_block_till_done()

    diagnostics = await _async_diagnostics(hass, hass_client, init_integration)
    assert diagnostics["monitor_notifications"] == {
        "malformed": {"-": {"count": 1, "frames": [malformed]}},
        "not_state": {
            "Event": {"count": 1, "frames": [other_root.replace(HOST, "**REDACTED**")]}
        },
        "unknown_system_variable": {
            "CLSID-SYSTEM-OTHER": {"count": 1, "frames": [variable]}
        },
        "invalid_device_key": {
            "CLSID-STATE-LIGHT": {"count": 1, "frames": [_state("DEVC_1").decode()]}
        },
        "unknown_device": {
            unknown_device: {
                "count": 2,
                "frames": [
                    _state(unknown_device).decode(),
                    _state(unknown_device, "CLSID-STATE-VALUE").decode(),
                ],
            }
        },
    }


async def test_ignored_notifications_bounded(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    ssh: FakeSSH,
    init_integration: MockConfigEntry,
) -> None:
    """Test that the notification log keeps a bounded size."""
    ssh.channel.feed(
        *(
            _state("DEVC_1", f"CLSID-STATE-UNKNOWN-{index}")
            for index in range(NOTIFICATION_MAX_KINDS + 5)
        ),
        *(
            _state("DEVC_1", "CLSID-STATE-UNKNOWN-0", f' pad="{"x" * 2000}"')
            for _ in range(NOTIFICATION_FRAMES_PER_KIND)
        ),
    )
    await hass.async_block_till_done()

    diagnostics = await _async_diagnostics(hass, hass_client, init_integration)

    kinds = diagnostics["monitor_notifications"]["invalid_device_key"]
    assert len(kinds) == NOTIFICATION_MAX_KINDS + 1
    assert kinds["other"]["count"] == 5
    assert len(kinds["other"]["frames"]) == NOTIFICATION_FRAMES_PER_KIND
    assert kinds["CLSID-STATE-UNKNOWN-0"]["count"] == NOTIFICATION_FRAMES_PER_KIND + 1
    assert [len(frame) for frame in kinds["CLSID-STATE-UNKNOWN-0"]["frames"]] == [
        NOTIFICATION_FRAME_MAX_CHARS
    ] * NOTIFICATION_FRAMES_PER_KIND


async def test_handled_and_discarded(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    gateway: FakeGateway,
    ssh: FakeSSH,
    init_integration: MockConfigEntry,
) -> None:
    """Test that handled notifications and discarded bytes are logged with their raw content."""
    variable_frame = _variable_notification(UPTIME_KEY)
    ssh.channel.feed(
        b"Event: scene 3 pressed\n" + _state(LAUNDRY),
        b"\n<> " + variable_frame,
        b"<State " + b"x" * RX_MAX_BUFFER_BYTES,
    )
    await hass.async_block_till_done()

    notifications = (await _async_diagnostics(hass, hass_client, init_integration))[
        "monitor_notifications"
    ]

    assert notifications["handled"] == {
        LAUNDRY: {"count": 1, "frames": [_state(LAUNDRY).decode()]},
        UPTIME_KEY: {"count": 1, "frames": [variable_frame.decode()]},
    }
    discarded = notifications["discarded"]
    assert discarded["noise"] == {
        "count": 3,
        "frames": ["Event: scene 3 pressed", "<", ">"],
    }
    assert discarded["overflow"]["count"] == 1
    assert discarded["overflow"]["frames"][0].startswith("<State xxx")


async def test_unknown_device_described(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    gateway: FakeGateway,
    ssh: FakeSSH,
    init_integration: MockConfigEntry,
) -> None:
    """Test that a notified device of an unlisted category is described by its state."""
    transmitter = "DEVC_00000000000000000000000000000001101"
    state = (
        f"<return><device_key>{transmitter}</device_key>"
        "<device_clsid>CLSID-DEVC-X-TX01</device_clsid><label>Hall switch</label>"
        "<states><state><state_clsid>CLSID-STATE-SCENE</state_clsid>"
        "<type>NUMERIC</type><values><value><index>0</index><value>1</value>"
        "</value></values></state></states></return>"
    )
    gateway.set(DEVICE_STATE, state)
    ssh.channel.feed(_state(transmitter, "CLSID-STATE-VALUE"))
    await hass.async_block_till_done()

    diagnostics = await _async_diagnostics(hass, hass_client, init_integration)

    assert "CLSID-DEVC-X-TX01" in diagnostics["raw_unknown_device_states"][transmitter]
    assert diagnostics["unsupported_device_types"]["CLSID-DEVC-X-TX01"] == {
        "model": None,
        "devices": [transmitter],
        "states": ["CLSID-STATE-SCENE"],
        "actions": [],
    }


def _push_logs(caplog: pytest.LogCaptureFixture) -> list[tuple[int, str]]:
    """Return the level and message of the visible logs about push updates."""
    return [
        (record.levelno, record.getMessage())
        for record in caplog.records
        if record.levelno >= logging.INFO and "ush updates" in record.getMessage()
    ]


async def test_reconnection(
    hass: HomeAssistant,
    gateway: FakeGateway,
    ssh: FakeSSH,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test that an outage is logged once, and its end when data is received.

    The delay before reconnecting doubles until then, even when the gateway
    accepts the channel and closes it at once.
    """
    caplog.set_level(logging.INFO)
    lost = f"No push updates from {HOST}, its devices are only polled: "
    ssh.connect_errors.append(OSError("Connection refused"))
    gateway.load_devices()
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert not ssh.connections
    assert _push_logs(caplog) == [
        (logging.WARNING, f"{lost}OSError('Connection refused')")
    ]

    await _async_backoff(hass, freezer)
    assert len(ssh.connections) == 1
    ssh.channel.feed(b"")
    await hass.async_block_till_done()
    assert ssh.connections[0].closed

    await _async_backoff(hass, freezer)
    assert len(ssh.connections) == 1
    await _async_backoff(hass, freezer)
    assert len(ssh.connections) == 2
    assert len(_push_logs(caplog)) == 1

    caplog.clear()
    ssh.channel.feed(b"\x00", b"")
    await hass.async_block_till_done()
    assert _push_logs(caplog) == [
        (logging.INFO, f"Push updates of {HOST} are back"),
        (logging.WARNING, f"{lost}channel closed by the gateway"),
    ]

    await _async_backoff(hass, freezer)
    assert len(ssh.connections) == 3


async def test_reconnection_delay_bounded(
    hass: HomeAssistant,
    ssh: FakeSSH,
    freezer: FrozenDateTimeFactory,
    init_integration: MockConfigEntry,
) -> None:
    """Test that the delay before reconnecting stops growing at 5 minutes."""
    ssh.open_error = OSError("Reset")
    ssh.channel.feed(b"")
    await hass.async_block_till_done()

    for count, seconds in enumerate((2, 4, 8, 16, 32, 64, 128, 256, 300, 300), 1):
        await _async_backoff(hass, freezer, seconds - 1)
        assert len(ssh.connections) == count
        await _async_backoff(hass, freezer, 1)
        assert len(ssh.connections) == count + 1


@pytest.mark.parametrize(
    "interrupted",
    [
        pytest.param(b'<State clsid="CLSID-ST', id="start tag"),
        pytest.param(b'<State clsid="CLSID-STATE-LIGHT"><a/>', id="content"),
    ],
)
async def test_interrupted_frame(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    gateway: FakeGateway,
    ssh: FakeSSH,
    freezer: FrozenDateTimeFactory,
    init_integration: MockConfigEntry,
    interrupted: bytes,
) -> None:
    """Test that a frame cut by a lost connection does not hide the next ones."""
    ssh.channel.feed(interrupted, b"")
    await hass.async_block_till_done()
    await _async_backoff(hass, freezer)

    ssh.channel.feed(_state(LAUNDRY), _state(GARDEN))
    await hass.async_block_till_done()

    assert _refreshed(gateway) == [LAUNDRY, GARDEN]
    diagnostics = await _async_diagnostics(hass, hass_client, init_integration)
    assert diagnostics["monitor_notifications"]["discarded"] == {
        "interrupted": {"count": 1, "frames": [interrupted.decode()]}
    }


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(
            asyncssh.ChannelOpenError(asyncssh.OPEN_CONNECT_FAILED, "Refused"),
            id="refused",
        ),
        pytest.param(OSError("Reset"), id="reset"),
    ],
)
async def test_channel_errors(
    hass: HomeAssistant,
    gateway: FakeGateway,
    ssh: FakeSSH,
    mock_config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
) -> None:
    """Test that a channel that cannot be opened closes the connection."""
    ssh.open_error = error
    gateway.load_devices()
    mock_config_entry.add_to_hass(hass)

    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    assert repr(error) in caplog.text
    assert ssh.connections[0].closed


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(b"not a key", id="not a key"),
        pytest.param(
            b"-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----",
            id="unusable key",
        ),
        pytest.param(b"\xff", id="undecodable body"),
        pytest.param(ClientError(), id="unreachable"),
        pytest.param(BrokenBody(ClientPayloadError()), id="interrupted body"),
        pytest.param(BrokenBody(TimeoutError()), id="stalled body"),
    ],
)
async def test_monitoring_key_unavailable(
    hass: HomeAssistant,
    gateway: FakeGateway,
    ssh: FakeSSH,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
    response: GatewayResponse,
) -> None:
    """Test that the monitor waits for a valid monitoring key before connecting."""
    valid_key = gateway.responses["SecureConnect"]
    gateway.set("SecureConnect", response)
    gateway.load_devices()
    mock_config_entry.add_to_hass(hass)

    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    assert ssh.connect_args is None
    assert "SecureConnect" in caplog.text

    gateway.set("SecureConnect", valid_key)
    await _async_backoff(hass, freezer)
    assert len(ssh.connections) == 1


async def test_unload(
    hass: HomeAssistant,
    gateway: FakeGateway,
    ssh: FakeSSH,
    freezer: FrozenDateTimeFactory,
    init_integration: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test that unloading the entry closes the tunnel and drops pending refreshes.

    Another refresh is running, with a command and a notification received
    meanwhile.
    """
    ssh.channel.feed(_state(STUDIO), _state(STUDIO))
    await hass.async_block_till_done()
    gate = gateway.hold(DEVICE_STATE)
    ssh.channel.feed(_state(LAUNDRY))
    await gate.reached.wait()
    await _async_turn_on_laundry(hass)
    ssh.channel.feed(_state(LAUNDRY))
    await ssh.channel.processed()

    assert await hass.config_entries.async_unload(init_integration.entry_id)
    gate.set()
    await hass.async_block_till_done()
    await _async_cooldown(hass, freezer)

    assert init_integration.state is ConfigEntryState.NOT_LOADED
    assert ssh.connections[0].closed
    assert _refreshed(gateway) == [STUDIO, LAUNDRY]
    assert "Unexpected exception" not in caplog.text
