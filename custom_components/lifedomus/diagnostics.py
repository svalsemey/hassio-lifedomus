"""Diagnostics support for Lifedomus.

Config entry diagnostics include the redacted entry, the gateway version and
push monitor status, the refresh state and parsed snapshots of every device
coordinator, the values of the system variables, and the raw XML returned by
Mobile/GetDevicesFromCatg for each device category. To reveal what the
integration does not support yet, they also include the log of the notifications
received by the push monitor, handled or ignored, with their last raw frames,
the raw state of the notified devices unknown to the coordinators, and the
gateway devices without Home Assistant device, grouped by type with their states
and actions. Device diagnostics include the snapshots and the raw
Mobile/GetDeviceState response of one device; the hub device yields the config
entry diagnostics.
"""

from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from functools import partial
from typing import Any, Final

from homeassistant.components.diagnostics import REDACTED, async_redact_data
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

from .api import LifedomusApiError
from .const import (
    CONF_ALARM_CODE,
    CONF_CERTIFICATE_FINGERPRINT,
    CONF_HOST,
    CONF_PASSWORD,
    CONF_SSH_HOST_KEY,
    CONF_USER_KEY,
    CONF_UUID,
    DOMAIN,
    LD_CLSID_DEVICE_CATEGORIES,
    LD_SYSTEM_VAR_SOLAR_AZIMUTH,
    LD_SYSTEM_VAR_SOLAR_ELEVATION,
    LD_SYSTEM_VAR_TIME_SOLARNOON,
    LD_SYSTEM_VAR_TIME_SUNLIGHT,
    LD_SYSTEM_VAR_TIME_SUNRISE,
    LD_SYSTEM_VAR_TIME_SUNSET,
    LdDeviceCategory,
)
from .coordinator import LifedomusCoordinator
from .data import LifedomusConfigEntry
from .monitor import NotificationOutcome

TO_REDACT: Final[frozenset[str]] = frozenset(
    {
        CONF_ALARM_CODE,
        CONF_CERTIFICATE_FINGERPRINT,
        CONF_HOST,
        CONF_PASSWORD,
        CONF_SSH_HOST_KEY,
        CONF_USER_KEY,
        CONF_UUID,
    }
)
# Entry values the gateway may echo in its responses and error messages. The
# password and the alarm code are never returned; blanking them in raw text
# would only mangle unrelated digits. The site key identifies a site of the
# gateway, like room keys, and is kept readable.
RAW_TEXT_REDACT: Final[tuple[str, ...]] = (CONF_HOST, CONF_USER_KEY, CONF_UUID)
# The times and the position of the sun locate the home.
_LOCATING_VARIABLES: Final = frozenset(
    {
        LD_SYSTEM_VAR_SOLAR_AZIMUTH,
        LD_SYSTEM_VAR_SOLAR_ELEVATION,
        LD_SYSTEM_VAR_TIME_SOLARNOON,
        LD_SYSTEM_VAR_TIME_SUNLIGHT,
        LD_SYSTEM_VAR_TIME_SUNRISE,
        LD_SYSTEM_VAR_TIME_SUNSET,
    }
)


@dataclass(slots=True)
class _UnsupportedDeviceType:
    """Devices of a type without Home Assistant device, with their states and actions."""

    model: str | None
    devices: list[str] = field(default_factory=list)
    states: set[str] = field(default_factory=set)
    actions: set[str] = field(default_factory=set)

    def as_dict(self) -> dict[str, Any]:
        """Return the type description with sorted states and actions."""
        return {
            "model": self.model,
            "devices": self.devices,
            "states": sorted(self.states),
            "actions": sorted(self.actions),
        }


async def _async_raw_response(
    entry: LifedomusConfigEntry,
    namespace: str,
    action: str,
    params: Mapping[str, object],
) -> str:
    """Return the redacted raw body of a gateway request, or the redacted error."""
    try:
        text = await entry.runtime_data.api.async_request_text(
            namespace, action, params
        )
    except LifedomusApiError as err:
        text = f"ERROR: {err}"
    return _redact_text(entry, text)


def _redact_text(entry: LifedomusConfigEntry, text: str) -> str:
    """Blank the entry identifiers found in a raw text."""
    for key in RAW_TEXT_REDACT:
        text = text.replace(entry.data[key], REDACTED)
    return text


def _device_model(device_clsid: str) -> str | None:
    """Return the model name of a device type, None when unknown."""
    return next(
        (
            models[device_clsid]
            for models in LD_CLSID_DEVICE_CATEGORIES.values()
            if device_clsid in models
        ),
        None,
    )


def _unsupported_device_types(
    hass: HomeAssistant, entry: LifedomusConfigEntry, raw_texts: Iterable[str]
) -> dict[str, dict[str, Any]]:
    """Describe, per type, the gateway devices without device in the config entry.

    The devices are read from raw GetDevicesFromCatg and GetDeviceState
    responses; each one is described once. Each type gives its model name when
    known, its device keys, and the state CLSIDs and property/action CLSID
    pairs of its devices. Responses that are not valid SOAP, such as request
    errors, are skipped.
    """
    api = entry.runtime_data.api
    device_registry = dr.async_get(hass)
    types: dict[str, _UnsupportedDeviceType] = {}
    described: set[str] = set()
    for text in raw_texts:
        try:
            returns = api.parse_returns(text, "diagnostics")
        except LifedomusApiError:
            continue
        for dev_el in (
            dev_el for ret in returns for dev_el in ret.findall("device") or (ret,)
        ):
            if (
                not (device_key := api.txt("device_key", dev_el))
                or device_key in described
                or device_registry.async_get_device_by_identifier(
                    (DOMAIN, device_key), entry.entry_id
                )
            ):
                continue
            described.add(device_key)
            device_clsid = api.txt("device_clsid", dev_el)
            device_type = types.setdefault(
                device_clsid, _UnsupportedDeviceType(_device_model(device_clsid))
            )
            device_type.devices.append(device_key)
            device_type.states.update(
                api.txt("state_clsid", st_el)
                for st_el in dev_el.findall("./states/state")
            )
            device_type.actions.update(
                f"{api.txt('prop_clsid', action_el)}/{api.txt('action_clsid', action_el)}"
                for action_el in dev_el.findall("./actions/action")
            )
    return {
        device_clsid: device_type.as_dict()
        for device_clsid, device_type in sorted(types.items())
    }


def _coordinator_diagnostics(
    entry: LifedomusConfigEntry, coordinator: LifedomusCoordinator[Any]
) -> dict[str, Any]:
    """Describe the refresh state of a coordinator.

    The cause of a translated error is given instead: it has the technical details.
    """
    error = coordinator.last_exception
    return {
        "last_update_success": coordinator.last_update_success,
        "last_exception": (
            None
            if error is None
            else _redact_text(entry, str(error.__cause__ or error))
        ),
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: LifedomusConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    runtime = entry.runtime_data
    raw_devices = {
        category: await _async_raw_response(
            entry, "Mobile", "GetDevicesFromCatg", {"category_clsid": category}
        )
        for category in LdDeviceCategory
    }
    # Devices notified by the gateway but unknown to the coordinators may belong
    # to a category the integration does not list: their state describes them.
    raw_unknown_devices = {
        device_key: await _async_raw_response(
            entry, "Mobile", "GetDeviceState", {"device_key": device_key}
        )
        for device_key in runtime.monitor.notifications.kinds(
            NotificationOutcome.UNKNOWN_DEVICE
        )
    }
    return {
        "entry": async_redact_data(entry.data, TO_REDACT),
        "gateway": {
            "version": runtime.version,
            "monitor_connected": runtime.monitor.is_connected,
        },
        "coordinators": {
            coordinator.name: {
                **_coordinator_diagnostics(entry, coordinator),
                "devices": {
                    key: asdict(device) for key, device in coordinator.data.items()
                },
            }
            for coordinator in runtime.coordinators
        },
        "system_variables": {
            **_coordinator_diagnostics(entry, runtime.system_variables),
            "values": async_redact_data(
                runtime.system_variables.data, _LOCATING_VARIABLES
            ),
        },
        "raw_devices_by_category": {
            category.name: text for category, text in raw_devices.items()
        },
        "raw_unknown_device_states": raw_unknown_devices,
        "monitor_notifications": runtime.monitor.notifications.as_dict(
            partial(_redact_text, entry)
        ),
        "unsupported_device_types": _unsupported_device_types(
            hass, entry, [*raw_devices.values(), *raw_unknown_devices.values()]
        ),
    }


async def async_get_device_diagnostics(
    hass: HomeAssistant, entry: LifedomusConfigEntry, device: dr.DeviceEntry
) -> dict[str, Any]:
    """Return diagnostics for a device; the hub device yields the entry diagnostics."""
    runtime = entry.runtime_data
    device_key = next(
        (identifier for domain, identifier in device.identifiers if domain == DOMAIN),
        None,
    )
    if device_key is None or device_key == runtime.uuid:
        return await async_get_config_entry_diagnostics(hass, entry)
    return {
        "device_key": device_key,
        "snapshots": {
            coordinator.name: asdict(coordinator.data[device_key])
            for coordinator in runtime.coordinators
            if device_key in coordinator.data
        },
        "raw_device_state": await _async_raw_response(
            entry, "Mobile", "GetDeviceState", {"device_key": device_key}
        ),
    }
