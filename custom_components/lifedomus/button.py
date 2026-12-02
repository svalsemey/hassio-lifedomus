"""Lifedomus button platform.

This platform exposes native Lifedomus "Push" buttons found in category
CLSID-DEVC-A-PC. Each entity triggers a CoreServices/ExecuteOneAction with
action_clsid 'CLSID-ACTION-PUSH' on press.

It also exposes 3 alarm actions per alarm device (CLSID-DEVC-S-PR):
 - "Full arming": CLSID-ACTION-ALARM-FULL-ARMING on prop CLSID-DEVC-PROP-ALARM-OPERATING-MODE
 - "Stop": CLSID-ACTION-ALARM-STOP on prop CLSID-DEVC-PROP-ALARM-OPERATING-MODE
 - "Acknowledge events": CLSID-ACTION-ALARM-ACKNOWLEDGE-EVENTS on prop CLSID-DEVC-PROP-ALARM-ACKNOWLEDGE-EVENTS
Alarm actions are sent with the alarm code stored in the config entry; without
it, the alarm buttons are unavailable.
"""

from collections.abc import Callable
from dataclasses import dataclass
from operator import attrgetter
from typing import Final, override
from xml.etree.ElementTree import Element

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .alarm import LdAlarmDevice
from .api import LifedomusApi, build_action_descriptor
from .const import (
    LD_ACTION_ALARM_EVENTS_ACKNOWLEDGE,
    LD_ACTION_ALARM_FULL_ARMING,
    LD_ACTION_ALARM_STOP,
    LD_ACTION_PUSH,
    LdDeviceCategory,
)
from .coordinator import LdCoordinator, LdCoordinatorConfig
from .data import LifedomusConfigEntry, LifedomusRuntimeData
from .entity import LifedomusEntity, async_track_device_entities
from .helpers import parse_device_identity

# Actions are serialized per platform to keep the load on the gateway moderate.
PARALLEL_UPDATES = 1


@dataclass(slots=True)
class LdPushButtonDevice:
    """Container for a parsed Lifedomus push button device."""

    device_key: str
    device_clsid: str
    label: str
    room_label: str
    push_prop_clsid: str | None


@dataclass(frozen=True, kw_only=True)
class LdAlarmButtonEntityDescription(ButtonEntityDescription):
    """Describe an alarm action button.

    The key is the suffix of the unique id. action_clsid is the action sent on
    press; prop_of returns the property CLSID carrying it, from the alarm
    snapshot.
    """

    action_clsid: str
    prop_of: Callable[[LdAlarmDevice], str | None]


ALARM_BUTTONS: Final[tuple[LdAlarmButtonEntityDescription, ...]] = (
    LdAlarmButtonEntityDescription(
        key="full_arming",
        translation_key="alarm_full_arming",
        action_clsid=LD_ACTION_ALARM_FULL_ARMING,
        prop_of=attrgetter("prop_operating_mode"),
    ),
    LdAlarmButtonEntityDescription(
        key="stop",
        translation_key="alarm_stop",
        action_clsid=LD_ACTION_ALARM_STOP,
        prop_of=attrgetter("prop_operating_mode"),
    ),
    LdAlarmButtonEntityDescription(
        key="ack_events",
        translation_key="alarm_ack_events",
        action_clsid=LD_ACTION_ALARM_EVENTS_ACKNOWLEDGE,
        prop_of=attrgetter("prop_ack_events"),
    ),
)


def _parse_push_button_device_element(
    api: LifedomusApi, dev_el: Element
) -> LdPushButtonDevice:
    """Parse a <device> element returned by GetDevicesFromCatg into a push button snapshot."""
    return LdPushButtonDevice(
        **parse_device_identity(api, dev_el),
        push_prop_clsid=next(
            (
                api.txt("prop_clsid", action_el) or None
                for action_el in dev_el.findall("./actions/action")
                if api.txt("action_clsid", action_el) == LD_ACTION_PUSH
            ),
            None,
        ),
    )


PUSH_BUTTON_COORDINATOR_CONFIG: Final[LdCoordinatorConfig[LdPushButtonDevice]] = (
    LdCoordinatorConfig(
        name="Lifedomus push button coordinator",
        category_clsid=LdDeviceCategory.ACTUATOR_REMOTE_CONTROL,
        parse_device=_parse_push_button_device_element,
    )
)


class LifedomusPushButton(LifedomusEntity[LdPushButtonDevice], ButtonEntity):
    """Lifedomus native push button entity."""

    _attr_name = None

    def __init__(
        self,
        coordinator: LdCoordinator[LdPushButtonDevice],
        device: LdPushButtonDevice,
        runtime: LifedomusRuntimeData,
    ) -> None:
        """Initialize the push button entity."""
        super().__init__(coordinator, device, runtime)
        self._attr_unique_id = device.device_key

    @property
    def _push_prop_clsid(self) -> str | None:
        """Return the property carrying the PUSH action, when the device exposes one."""
        return device.push_prop_clsid if (device := self.device) is not None else None

    @property
    @override
    def available(self) -> bool:
        """Return False when the device exposes no PUSH action."""
        return super().available and self._push_prop_clsid is not None

    @override
    async def async_press(self) -> None:
        """Send the PUSH action to the device."""
        if (prop_clsid := self._push_prop_clsid) is not None:
            await self._async_execute_action(prop_clsid, LD_ACTION_PUSH)


class LifedomusAlarmActionButton(LifedomusEntity[LdAlarmDevice], ButtonEntity):
    """Alarm action button (Full arming, Stop, Acknowledge events)."""

    entity_description: LdAlarmButtonEntityDescription

    def __init__(
        self,
        coordinator: LdCoordinator[LdAlarmDevice],
        device: LdAlarmDevice,
        runtime: LifedomusRuntimeData,
        description: LdAlarmButtonEntityDescription,
    ) -> None:
        """Initialize the alarm action button."""
        super().__init__(coordinator, device, runtime)
        self.entity_description = description
        self._alarm_code = runtime.alarm_code
        self._attr_unique_id = f"{device.device_key}::alarm_btn::{description.key}"

    @property
    def _prop_clsid(self) -> str | None:
        """Return the property carrying the action, when the alarm exposes it."""
        return (
            self.entity_description.prop_of(device)
            if (device := self.device) is not None
            else None
        )

    @property
    @override
    def available(self) -> bool:
        """Return False without stored alarm code, or when the alarm does not expose the action property."""
        return (
            super().available
            and bool(self._alarm_code)
            and self._prop_clsid is not None
        )

    @override
    async def async_press(self) -> None:
        """Send the alarm action with the stored access code."""
        if (prop_clsid := self._prop_clsid) is not None:
            await self._async_execute_action(
                prop_clsid,
                self.entity_description.action_clsid,
                build_action_descriptor({"password": self._alarm_code}),
            )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: LifedomusConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Lifedomus buttons from a config entry."""
    runtime = entry.runtime_data
    async_add_entities(
        [
            *async_track_device_entities(
                entry,
                runtime.push_button,
                async_add_entities,
                lambda device: (
                    LifedomusPushButton(runtime.push_button, device, runtime),
                ),
            ),
            *async_track_device_entities(
                entry,
                runtime.alarm,
                async_add_entities,
                lambda device: (
                    LifedomusAlarmActionButton(
                        runtime.alarm, device, runtime, description
                    )
                    for description in ALARM_BUTTONS
                ),
            ),
        ]
    )
