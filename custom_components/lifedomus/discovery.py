"""Lifedomus multicast discovery helpers.

This module implements the UDP multicast probe used by Lifedomus gateways to
respond with their name, IP, and UUID. It is used by the config flow and by
the background discovery run while the integration is loaded.
"""

import asyncio
from dataclasses import dataclass
from ipaddress import IPv4Address
import logging
import socket
import struct
from typing import Final, override

from homeassistant.components import network
from homeassistant.core import HomeAssistant

from .const import (
    DISCOVERY_MCAST_ADDR,
    DISCOVERY_MCAST_PORT,
    DISCOVERY_PACKET_PREFIX,
    DISCOVERY_PACKET_SUFFIX,
    DISCOVERY_TIMEOUT_S,
)

_LOGGER = logging.getLogger(__name__)

# Number of probes sent on each network, spread over the discovery timeout.
_PROBE_COUNT: Final = 2

# Response packet layout: total length byte, name length byte followed by the
# ASCII name, and an ASCII UUID before a trailing byte.
RESP_IDX_EXPECTED_LEN: Final[int] = 2
RESP_IDX_NAME_LEN: Final[int] = 5
RESP_NAME_START: Final[int] = 6
RESP_UUID_LEN: Final[int] = 40
RESP_UUID_TRAILER_LEN: Final[int] = 1
# Shorter responses cannot hold the UUID section.
RESP_MIN_LEN: Final[int] = 42


@dataclass(frozen=True)
class LifedomusDiscoveredDevice:
    """Container for a discovered Lifedomus gateway."""

    name: str
    host: str
    uuid: str


def _build_probe_payload(source_port: int) -> bytes:
    """Build the discovery probe payload carrying the port expecting the responses."""
    return (
        DISCOVERY_PACKET_PREFIX
        + source_port.to_bytes(length=2, byteorder="big")
        + DISCOVERY_PACKET_SUFFIX
    )


def _parse_response(data: bytes, host: str) -> LifedomusDiscoveredDevice | None:
    """Parse a discovery response, or return None when it is malformed.

    A response is valid when its length byte matches its size, its name fits
    in the packet and both its name and UUID are ASCII.
    """
    if len(data) < RESP_MIN_LEN or data[RESP_IDX_EXPECTED_LEN] != len(data):
        return None
    if (name_end := RESP_NAME_START + data[RESP_IDX_NAME_LEN]) > len(data):
        return None
    try:
        return LifedomusDiscoveredDevice(
            name=data[RESP_NAME_START:name_end].decode("ascii"),
            host=host,
            uuid=data[
                -(RESP_UUID_LEN + RESP_UUID_TRAILER_LEN) : -RESP_UUID_TRAILER_LEN
            ].decode("ascii"),
        )
    except UnicodeDecodeError:
        return None


class _DiscoveryProtocol(asyncio.DatagramProtocol):
    """Datagram protocol collecting discovery responses, deduplicated by UUID."""

    def __init__(self) -> None:
        """Initialize the response store."""
        self.results: dict[str, LifedomusDiscoveredDevice] = {}

    @override
    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        """Store the gateway described by a valid response."""
        if (parsed := _parse_response(data, addr[0])) is not None:
            self.results[parsed.uuid] = parsed


async def _async_open_endpoint(
    source: IPv4Address, protocol: _DiscoveryProtocol
) -> asyncio.DatagramTransport:
    """Open a socket probing the network of a source address.

    The socket receives the responses whatever the address they are sent to.

    Raises:
        OSError: If the address is no longer available.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    try:
        # The ephemeral source port is embedded in the probe payload.
        sock.bind(("", 0))
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, source.packed)
        # A TTL of 1 keeps the probe on the local segment.
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, struct.pack("b", 1))
        sock.setblocking(False)
        # The transport owns the socket from here on.
        transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
            lambda: protocol, sock=sock
        )
    except OSError:
        sock.close()
        raise
    return transport


async def async_discover_lifedomus(
    hass: HomeAssistant, timeout: float = DISCOVERY_TIMEOUT_S
) -> list[LifedomusDiscoveredDevice]:
    """Probe the networks of Home Assistant and collect the discovery responses.

    The probe leaves through every network adapter enabled in Home Assistant,
    and several times, since multicast datagrams get lost. Discovery is best
    effort: an adapter that cannot be used is skipped.
    """
    protocol = _DiscoveryProtocol()
    transports: list[asyncio.DatagramTransport] = []
    try:
        for source in await network.async_get_enabled_source_ips(hass):
            if not isinstance(source, IPv4Address):
                continue
            try:
                transports.append(await _async_open_endpoint(source, protocol))
            except OSError as err:
                _LOGGER.debug("Cannot probe the network of %s: %s", source, err)
        for _ in range(_PROBE_COUNT if transports else 0):
            for transport in transports:
                transport.sendto(
                    _build_probe_payload(transport.get_extra_info("sockname")[1]),
                    (DISCOVERY_MCAST_ADDR, DISCOVERY_MCAST_PORT),
                )
            await asyncio.sleep(timeout / _PROBE_COUNT)
    finally:
        for transport in transports:
            transport.close()
    return list(protocol.results.values())
