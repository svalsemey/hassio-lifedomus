"""Tests for the Lifedomus multicast discovery."""

import asyncio
from collections.abc import AsyncGenerator
from unittest.mock import patch

from custom_components.lifedomus.const import (
    DISCOVERY_PACKET_PREFIX,
    DISCOVERY_PACKET_SUFFIX,
)
from custom_components.lifedomus.discovery import (
    LifedomusDiscoveredDevice,
    async_discover_lifedomus,
)
import pytest

from homeassistant.core import HomeAssistant

LOCALHOST = "127.0.0.1"
HOME_UUID = b"h0m3g4t3w4y00000000000000000000000000001"
GARAGE_UUID = b"g4r4g3g4t3w4y000000000000000000000000002"


class FakeGatewayResponder(asyncio.DatagramProtocol):
    """Gateway answering the discovery probe with canned responses."""

    def __init__(self) -> None:
        """Initialize the responder without responses."""
        self.responses: list[bytes] = []
        self.probes: list[tuple[bytes, tuple[str, int]]] = []
        self.transport: asyncio.DatagramTransport

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        """Store the transport used to answer."""
        assert isinstance(transport, asyncio.DatagramTransport)
        self.transport = transport

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        """Record the probe and send the responses back to its sender."""
        self.probes.append((data, addr))
        for response in self.responses:
            self.transport.sendto(response, addr)


@pytest.fixture(name="responder")
async def responder_fixture(
    socket_enabled: None,
) -> AsyncGenerator[FakeGatewayResponder]:
    """Answer the probe from a local UDP port standing for the multicast group."""
    transport, protocol = await asyncio.get_running_loop().create_datagram_endpoint(
        FakeGatewayResponder, local_addr=(LOCALHOST, 0)
    )
    with patch.multiple(
        "custom_components.lifedomus.discovery",
        DISCOVERY_MCAST_ADDR=LOCALHOST,
        DISCOVERY_MCAST_PORT=transport.get_extra_info("sockname")[1],
    ):
        yield protocol
    transport.close()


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


async def test_discovery(hass: HomeAssistant, responder: FakeGatewayResponder) -> None:
    """Test the probe and the parsing of the gateway responses."""
    responder.responses = [
        _response(b"Home", HOME_UUID),
        _response(b"Home", HOME_UUID),
        _response(b"Garage", GARAGE_UUID),
        # Malformed responses: too short, wrong total length, name beyond the
        # packet, non-ASCII name and UUID.
        b"\x00" * 10,
        _response(b"Shed", HOME_UUID, length=200),
        _response(b"Shed", HOME_UUID, name_length=200),
        _response("Café".encode(), HOME_UUID),
        _response(b"Shed", "é".encode() * 20),
    ]

    devices = await async_discover_lifedomus(hass, timeout=0.2)

    assert sorted(devices, key=lambda device: device.name) == [
        LifedomusDiscoveredDevice("Garage", LOCALHOST, GARAGE_UUID.decode()),
        LifedomusDiscoveredDevice("Home", LOCALHOST, HOME_UUID.decode()),
    ]
    [(probe, (_, source_port))] = responder.probes
    assert probe == (
        DISCOVERY_PACKET_PREFIX
        + source_port.to_bytes(length=2, byteorder="big")
        + DISCOVERY_PACKET_SUFFIX
    )


async def test_socket_error(hass: HomeAssistant) -> None:
    """Test that a socket that cannot be set up yields no gateway."""
    with patch("custom_components.lifedomus.discovery.socket.socket") as socket_class:
        socket_class.return_value.bind.side_effect = OSError("Address in use")

        assert await async_discover_lifedomus(hass) == []

    socket_class.return_value.close.assert_called_once()
