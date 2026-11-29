"""Lifedomus multicast discovery helpers.

This module implements the UDP multicast probe used by Lifedomus gateways to
respond with their name, IP, and UUID. It is used by the config flow and by
the background discovery run while the integration is loaded.
"""

import asyncio
from dataclasses import dataclass
import socket
import struct
from typing import Final

from homeassistant.core import HomeAssistant

from .const import (
    DISCOVERY_MCAST_ADDR,
    DISCOVERY_MCAST_PORT,
    DISCOVERY_PACKET_PREFIX,
    DISCOVERY_PACKET_SUFFIX,
    DISCOVERY_TIMEOUT_S,
)

# Response packet layout constants
RESP_MIN_TOTAL_LEN: Final[int] = 10
RESP_MIN_UUID_SECTION_TOTAL_LEN: Final[int] = 42
RESP_IDX_EXPECTED_LEN: Final[int] = 2
RESP_IDX_NAME_LEN: Final[int] = 5
RESP_NAME_START: Final[int] = 6
RESP_UUID_LEN: Final[int] = 40
RESP_UUID_TRAILER_LEN: Final[int] = 1


@dataclass(frozen=True)
class LifedomusDiscoveredDevice:
    """Container for a discovered Lifedomus gateway."""

    name: str
    host: str
    uuid: str


def _build_probe_payload(source_port: int) -> bytes:
    """Build the discovery probe payload."""
    payload = bytearray(DISCOVERY_PACKET_PREFIX)
    payload.extend(source_port.to_bytes(length=2, byteorder="big"))
    payload.extend(DISCOVERY_PACKET_SUFFIX)
    return bytes(payload)


def _is_basic_length_valid(data: bytes) -> bool:
    """Return True when the packet has at least the minimum total length."""
    return bool(data) and len(data) >= RESP_MIN_TOTAL_LEN


def _has_expected_length(data: bytes) -> bool:
    """Validate the 'expected length' byte against the actual packet length."""
    try:
        return data[RESP_IDX_EXPECTED_LEN] == len(data)
    except IndexError:
        return False


def _extract_name(data: bytes) -> str | None:
    """Extract and decode the gateway name from the response, or None on failure."""
    try:
        name_len = data[RESP_IDX_NAME_LEN]
        start = RESP_NAME_START
        end = start + name_len
        if end > len(data):
            return None
        return data[start:end].decode("ascii")
    except IndexError, UnicodeDecodeError:
        return None


def _extract_uuid(data: bytes) -> str | None:
    """Extract and decode the UUID from the tail section, or None on failure."""
    if len(data) < RESP_MIN_UUID_SECTION_TOTAL_LEN:
        return None
    start = -(RESP_UUID_LEN + RESP_UUID_TRAILER_LEN)
    end = -RESP_UUID_TRAILER_LEN
    try:
        return data[start:end].decode("ascii")
    except UnicodeDecodeError:
        return None


def _parse_response(
    data: bytes, addr: tuple[str, int]
) -> LifedomusDiscoveredDevice | None:
    """Parse a discovery response into a structured result.

    The parser performs a sequence of small validations with early exits to keep
    branching low while maintaining strictness:
      - basic length check,
      - expected total length byte matches actual length,
      - name slice is within bounds and ASCII-decodable,
      - UUID tail section has the required minimal size and is ASCII-decodable.
    """
    if not _is_basic_length_valid(data):
        return None

    if not _has_expected_length(data):
        return None

    name = _extract_name(data)
    if name is None:
        return None

    uuid = _extract_uuid(data)
    if uuid is None:
        return None

    host = addr[0]
    return LifedomusDiscoveredDevice(name=name, host=host, uuid=uuid)


class _DiscoveryProtocol(asyncio.DatagramProtocol):
    """Datagram protocol collecting discovery responses, deduplicated by UUID."""

    def __init__(self) -> None:
        """Initialize the response store."""
        self.results: dict[str, LifedomusDiscoveredDevice] = {}

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        """Store the gateway described by a valid response."""
        if (parsed := _parse_response(data, addr)) is not None:
            self.results[parsed.uuid] = parsed


async def async_discover_lifedomus(
    hass: HomeAssistant, timeout: float = DISCOVERY_TIMEOUT_S
) -> list[LifedomusDiscoveredDevice]:
    """Send a multicast probe and collect Lifedomus discovery responses.

    Discovery is best effort: a socket error returns an empty list.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    try:
        # The ephemeral source port is embedded in the probe payload.
        sock.bind(("", 0))
        # A TTL of 1 keeps the probe on the local segment.
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, struct.pack("b", 1))
        sock.setblocking(False)
        transport, protocol = await asyncio.get_running_loop().create_datagram_endpoint(
            _DiscoveryProtocol, sock=sock
        )
    except OSError:
        sock.close()
        return []

    # The transport owns the socket from here on.
    try:
        transport.sendto(
            _build_probe_payload(sock.getsockname()[1]),
            (DISCOVERY_MCAST_ADDR, DISCOVERY_MCAST_PORT),
        )
        await asyncio.sleep(timeout)
    finally:
        transport.close()
    return list(protocol.results.values())
