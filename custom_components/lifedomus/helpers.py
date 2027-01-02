"""Helper functions for the Lifedomus integration."""

from contextlib import suppress
from typing import TypedDict
from xml.etree.ElementTree import Element

from yarl import URL

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.util.network import is_ip_address

from .api import LifedomusApi
from .const import DOMAIN, LD_CLSID_DEVICE_CATEGORIES, MANUFACTURER
from .coordinator import LdDeviceSnapshot


def host_of(address: str) -> str:
    """Return the host of an address, which may have a scheme, a port or a path.

    An address that cannot be read is returned unchanged.
    """
    if not is_ip_address(address):
        # yarl raises an IndexError for brackets followed by an empty host.
        with suppress(IndexError, ValueError):
            return URL(address if "://" in address else f"//{address}").host or address
    return address


class LdDeviceIdentity(TypedDict):
    """Identity fields shared by every device snapshot."""

    device_key: str
    device_clsid: str
    label: str
    room_label: str


def parse_device_identity(api: LifedomusApi, dev_el: Element) -> LdDeviceIdentity:
    """Return the identity fields of a <device> element; the label defaults to the key."""
    device_key = api.txt("device_key", dev_el)
    return LdDeviceIdentity(
        device_key=device_key,
        device_clsid=api.txt("device_clsid", dev_el),
        label=api.txt("label", dev_el) or device_key,
        room_label=api.txt("room_label", dev_el),
    )


def state_text(
    api: LifedomusApi, dev_el: Element, state_clsid: str, field: str = "value"
) -> str | None:
    """Return a field of the first value of the device state with the given CLSID."""
    return next(
        (
            api.txt_path(st_el, f"./values/value/{field}")
            for st_el in dev_el.findall("./states/state")
            if api.txt("state_clsid", st_el) == state_clsid
        ),
        None,
    )


def _resolve_device_model(device_clsid: str) -> str:
    """Return the model name for a device type CLSID.

    Device type CLSIDs embed their category CLSID as a prefix, allowing a direct
    lookup in the nested category mapping. Unknown CLSIDs are returned unchanged
    so the raw identifier remains visible in the device registry.
    """
    return next(
        (
            types.get(device_clsid, device_clsid)
            for category, types in LD_CLSID_DEVICE_CATEGORIES.items()
            if device_clsid.startswith(category)
        ),
        device_clsid,
    )


def build_device_info(device: LdDeviceSnapshot, *, via_device_id: str) -> DeviceInfo:
    """Create the DeviceInfo of a Lifedomus device linked to the hub device."""
    return DeviceInfo(
        identifiers={(DOMAIN, device.device_key)},
        manufacturer=MANUFACTURER,
        model=_resolve_device_model(device.device_clsid),
        name=device.label,
        suggested_area=device.room_label or None,
        via_device_id=via_device_id,
    )
