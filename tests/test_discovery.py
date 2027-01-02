"""Tests for the Lifedomus multicast discovery."""

import asyncio
from collections.abc import Callable, Generator
from functools import partial
from ipaddress import IPv4Address, IPv6Address
import socket
from unittest.mock import MagicMock, patch

from custom_components.lifedomus.const import (
    DISCOVERY_MCAST_ADDR,
    DISCOVERY_MCAST_PORT,
    DISCOVERY_PACKET_PREFIX,
    DISCOVERY_PACKET_SUFFIX,
    DISCOVERY_TIMEOUT_S,
)
from custom_components.lifedomus.discovery import (
    LifedomusDiscoveredDevice,
    async_discover_lifedomus,
)
import pytest

from homeassistant.core import HomeAssistant

HOME = "192.168.1.5"
GUEST = "192.168.2.5"
HOME_HOST = "192.168.1.10"
GARAGE_HOST = "192.168.2.10"
HOME_UUID = b"h0m3g4t3w4y00000000000000000000000000001"
GARAGE_UUID = b"g4r4g3g4t3w4y000000000000000000000000002"


class FakeTransport:
    """Datagram transport of a probing socket."""

    def __init__(
        self, network: FakeNetwork, sock: FakeSocket, protocol: asyncio.DatagramProtocol
    ) -> None:
        """Initialize the transport of a bound socket."""
        self._network = network
        self._sock = sock
        self._protocol = protocol
        self.closed = False

    def get_extra_info(self, name: str) -> tuple[str, int]:
        """Return the address of the socket."""
        return {"sockname": self._sock.address}[name]

    def sendto(self, data: bytes, addr: tuple[str, int]) -> None:
        """Record a probe, whose responses come while the discovery waits."""
        source = self._sock.source
        self._network.probes.append((source, data, addr))
        if answers := self._network.answers.get(source):
            self._network.pending += [
                partial(
                    self._protocol.datagram_received,
                    response,
                    (host, DISCOVERY_MCAST_PORT),
                )
                for response, host in answers.pop(0)
            ]

    def close(self) -> None:
        """Close the transport."""
        self.closed = True


class FakeSocket:
    """UDP socket bound to an address of Home Assistant."""

    def __init__(self, network: FakeNetwork) -> None:
        """Initialize an unbound socket."""
        self._network = network
        self.address = ("", 0)
        self.options: dict[tuple[int, int], bytes] = {}
        self.setblocking = MagicMock()
        self.close = MagicMock()

    def bind(self, address: tuple[str, int]) -> None:
        """Bind the socket to an ephemeral port."""
        self.address = (address[0], 50000 + len(self._network.sockets))

    def setsockopt(self, level: int, option: int, value: bytes) -> None:
        """Record an option, unless it names an address that is gone."""
        if value in self._network.gone:
            raise OSError("Cannot assign requested address")
        self.options[level, option] = value

    @property
    def source(self) -> str:
        """Return the address whose network receives the probes."""
        return str(IPv4Address(self.options[socket.IPPROTO_IP, socket.IP_MULTICAST_IF]))


class FakeNetwork:
    """Networks of Home Assistant and the gateways answering on them."""

    def __init__(self) -> None:
        """Initialize a network without adapter."""
        self.sources: list[IPv4Address | IPv6Address] = []
        # Addresses lost since Home Assistant listed them.
        self.gone: set[bytes] = set()
        # Responses to each successive probe, with their sender, by network.
        self.answers: dict[str, list[list[tuple[bytes, str]]]] = {}
        self.sockets: list[FakeSocket] = []
        self.transports: list[FakeTransport] = []
        self.probes: list[tuple[str, bytes, tuple[str, int]]] = []
        self.pending: list[Callable[[], None]] = []
        self.delays: list[float] = []

    def open_socket(self, *_: int) -> FakeSocket:
        """Return a new socket."""
        self.sockets.append(FakeSocket(self))
        return self.sockets[-1]

    async def create_endpoint(
        self, factory: Callable[[], asyncio.DatagramProtocol], *, sock: FakeSocket
    ) -> tuple[FakeTransport, asyncio.DatagramProtocol]:
        """Attach a protocol to a socket."""
        protocol = factory()
        self.transports.append(FakeTransport(self, sock, protocol))
        return self.transports[-1], protocol

    async def sleep(self, delay: float) -> None:
        """Deliver the responses to the probes sent before waiting."""
        self.delays.append(delay)
        while self.pending:
            self.pending.pop(0)()

    async def enabled_source_ips(
        self, _hass: HomeAssistant
    ) -> list[IPv4Address | IPv6Address]:
        """Return the addresses of the adapters enabled in Home Assistant."""
        return self.sources


@pytest.fixture(name="network")
def network_fixture(hass: HomeAssistant) -> Generator[FakeNetwork]:
    """Simulate the sockets and the network adapters used by the discovery."""
    fake = FakeNetwork()
    module = "custom_components.lifedomus.discovery"
    with (
        patch(f"{module}.socket.socket", fake.open_socket),
        patch(
            f"{module}.network.async_get_enabled_source_ips", fake.enabled_source_ips
        ),
        patch(f"{module}.asyncio.sleep", fake.sleep),
        patch.object(hass.loop, "create_datagram_endpoint", fake.create_endpoint),
    ):
        yield fake


def _response(
    name: bytes,
    uuid: bytes,
    *,
    length: int | None = None,
    name_length: int | None = None,
) -> bytes:
    """Build a gateway response; the overrides corrupt its length bytes."""
    packet = bytearray(b"\x02\x01\x00\x00\x00")
    packet += bytes([len(name) if name_length is None else name_length])
    packet += name + b"\x00" + uuid + b"\x00"
    packet[2] = len(packet) if length is None else length
    return bytes(packet)


async def test_discovery(hass: HomeAssistant, network: FakeNetwork) -> None:
    """Test the probes and the parsing of the gateway responses."""
    network.sources = [IPv4Address(HOME)]
    network.answers[HOME] = [
        [
            (_response(b"Home", HOME_UUID), HOME_HOST),
            (_response(b"Garage", GARAGE_UUID), GARAGE_HOST),
            # Malformed responses: too short, wrong total length, name beyond
            # the packet, non-ASCII name and UUID.
            (b"\x00" * 10, HOME_HOST),
            (_response(b"Shed", HOME_UUID, length=200), HOME_HOST),
            (_response(b"Shed", HOME_UUID, name_length=200), HOME_HOST),
            (_response("Café".encode(), HOME_UUID), HOME_HOST),
            (_response(b"Shed", "é".encode() * 20), HOME_HOST),
        ]
    ]

    assert await async_discover_lifedomus(hass) == [
        LifedomusDiscoveredDevice("Home", HOME_HOST, HOME_UUID.decode()),
        LifedomusDiscoveredDevice("Garage", GARAGE_HOST, GARAGE_UUID.decode()),
    ]

    [sock] = network.sockets
    probe = (
        DISCOVERY_PACKET_PREFIX
        + sock.address[1].to_bytes(length=2, byteorder="big")
        + DISCOVERY_PACKET_SUFFIX
    )
    assert (
        network.probes
        == [(HOME, probe, (DISCOVERY_MCAST_ADDR, DISCOVERY_MCAST_PORT))] * 2
    )
    assert sock.options[socket.IPPROTO_IP, socket.IP_MULTICAST_TTL] == b"\x01"
    sock.setblocking.assert_called_once_with(False)
    assert network.delays == [DISCOVERY_TIMEOUT_S / 2] * 2
    assert network.transports[0].closed


async def test_lost_probe(hass: HomeAssistant, network: FakeNetwork) -> None:
    """Test that a gateway missing the first probe is found by the next one."""
    network.sources = [IPv4Address(HOME)]
    network.answers[HOME] = [[], [(_response(b"Home", HOME_UUID), HOME_HOST)]]

    assert await async_discover_lifedomus(hass) == [
        LifedomusDiscoveredDevice("Home", HOME_HOST, HOME_UUID.decode())
    ]


async def test_every_adapter(hass: HomeAssistant, network: FakeNetwork) -> None:
    """Test that every network is probed, and a gateway on two networks found once."""
    network.sources = [IPv6Address("fe80::1%1"), IPv4Address(HOME), IPv4Address(GUEST)]
    home = (_response(b"Home", HOME_UUID), HOME_HOST)
    network.answers = {
        HOME: [[home]],
        GUEST: [[home, (_response(b"Garage", GARAGE_UUID), GARAGE_HOST)]],
    }

    assert await async_discover_lifedomus(hass) == [
        LifedomusDiscoveredDevice("Home", HOME_HOST, HOME_UUID.decode()),
        LifedomusDiscoveredDevice("Garage", GARAGE_HOST, GARAGE_UUID.decode()),
    ]
    assert [(sock.address[0], sock.source) for sock in network.sockets] == [
        ("", HOME),
        ("", GUEST),
    ]
    assert all(transport.closed for transport in network.transports)


async def test_unusable_adapter(hass: HomeAssistant, network: FakeNetwork) -> None:
    """Test that an adapter without its address is skipped."""
    network.sources = [IPv4Address(HOME), IPv4Address(GUEST)]
    network.gone = {IPv4Address(HOME).packed}
    network.answers[GUEST] = [[(_response(b"Garage", GARAGE_UUID), GARAGE_HOST)]]

    assert await async_discover_lifedomus(hass) == [
        LifedomusDiscoveredDevice("Garage", GARAGE_HOST, GARAGE_UUID.decode())
    ]
    network.sockets[0].close.assert_called_once()


async def test_no_adapter(hass: HomeAssistant, network: FakeNetwork) -> None:
    """Test that nothing is probed without an enabled adapter."""
    assert await async_discover_lifedomus(hass) == []
    assert not network.sockets
    assert not network.delays
