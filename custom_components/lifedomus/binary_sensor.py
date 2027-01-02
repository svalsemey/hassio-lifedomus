"""Binary sensor platform for Lifedomus.

This platform queries the Lifedomus gateway for all detectors in the "detector"
category (CLSID-DEVC-S-DT) and exposes them as Home Assistant binary_sensor entities.
It also exposes alarm boolean states for devices in "alarm" category (CLSID-DEVC-S-PR)
as binary sensors attached to the alarm device.

Heat demand indicators (CLSID-DEVC-A-CC15) from the climate control category
are exposed as read-only binary sensors fed by the shared climate coordinator,
since they only report CLSID-STATE-DEVC-FLOOR-HEATING and have no actuator.

State handling:

 - The state with state_clsid 'CLSID-STATE-TRIGGERRED' (Note: spelling as returned by Lifedomus
   XML) is prioritized:
   * If it has no <value>, the entity state is unknown (is_on=None).
   * If it has a boolean value ("true"/"false"), it is used.
 - Otherwise, the first state with <type>BOOLEAN is used as on/off value.
 - If no boolean <value> exists, the entity remains available with an unknown state (is_on=None).

 Alarm boolean mapping comes from alarm.ALARM_BOOL_STATES.
"""

from dataclasses import dataclass
from typing import Final, override
from xml.etree.ElementTree import Element

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .alarm import (
    ALARM_BOOL_STATES,
    LdAlarmBinarySensorEntityDescription,
    LdAlarmDevice,
)
from .api import LifedomusApi, SystemVariableValue, parse_bool
from .climate import LdClimateDevice
from .const import (
    LD_CLSID_SYSTEM_VARIABLES,
    LD_DEVICE_TYPE_FLOOR_HEATING,
    LD_STATE_TRIGGERED,
    LdDeviceCategory,
)
from .coordinator import LdCoordinator, LdCoordinatorConfig
from .data import LifedomusConfigEntry, LifedomusRuntimeData
from .entity import (
    LifedomusEntity,
    LifedomusSystemVariableEntity,
    async_track_device_entities,
)
from .helpers import parse_device_identity

# Read-only entities fed by shared coordinators
PARALLEL_UPDATES = 0

# Map device clsid to HA device class.
DEVICE_CLASS_BY_CLSID: Final[dict[str, BinarySensorDeviceClass]] = {
    "CLSID-DEVC-S-DT01": BinarySensorDeviceClass.PROBLEM,
    "CLSID-DEVC-S-DT05": BinarySensorDeviceClass.MOISTURE,
    "CLSID-DEVC-S-DT08": BinarySensorDeviceClass.SMOKE,
    "CLSID-DEVC-S-DT09": BinarySensorDeviceClass.MOTION,
    "CLSID-DEVC-S-DT10": BinarySensorDeviceClass.OPENING,
}


@dataclass(slots=True)
class LdDetectorDevice:
    """Container for a parsed Lifedomus binary sensor."""

    device_key: str
    device_clsid: str
    label: str
    room_label: str
    is_on: bool | None  # None means unknown


def _parse_detector_device_element(
    api: LifedomusApi, dev_el: Element
) -> LdDetectorDevice:
    """Parse a <device> element returned by GetDevicesFromCatg into a sensor snapshot.

    The triggered state wins, even without value; otherwise the first boolean
    state reporting true or false is used.
    """
    states = dev_el.findall("./states/state")
    if (
        triggered := next(
            (st for st in states if api.txt("state_clsid", st) == LD_STATE_TRIGGERED),
            None,
        )
    ) is not None:
        is_on = parse_bool(api.txt_path(triggered, "./values/value/value"))
    else:
        is_on = next(
            (
                value
                for st in states
                if api.txt("type", st).upper() == "BOOLEAN"
                and (value := parse_bool(api.txt_path(st, "./values/value/value")))
                is not None
            ),
            None,
        )
    return LdDetectorDevice(**parse_device_identity(api, dev_el), is_on=is_on)


DETECTOR_COORDINATOR_CONFIG: Final[LdCoordinatorConfig[LdDetectorDevice]] = (
    LdCoordinatorConfig(
        name="Lifedomus binary sensor coordinator",
        category_clsid=LdDeviceCategory.SURVEILLANCE_DETECTOR,
        parse_device=_parse_detector_device_element,
    )
)


class LifedomusBinarySensor(LifedomusEntity[LdDetectorDevice], BinarySensorEntity):
    """Lifedomus detector entity."""

    _attr_name = None

    def __init__(
        self,
        coordinator: LdCoordinator[LdDetectorDevice],
        device: LdDetectorDevice,
        runtime: LifedomusRuntimeData,
    ) -> None:
        """Initialize the detector entity."""
        super().__init__(coordinator, device, runtime)
        self._attr_unique_id = device.device_key
        self._attr_device_class = DEVICE_CLASS_BY_CLSID.get(device.device_clsid)
        self._apply_device_snapshot(device)

    @override
    def _apply_device_snapshot(self, device: LdDetectorDevice) -> None:
        """Copy the boolean state from the snapshot."""
        self._attr_is_on = device.is_on


class LifedomusHeatingDemandBinarySensor(
    LifedomusEntity[LdClimateDevice], BinarySensorEntity
):
    """Heat demand indicator of a heating channel (CLSID-DEVC-A-CC15).

    The device only reports the boolean state CLSID-STATE-DEVC-FLOOR-HEATING
    and exposes no actuator, so it is read through the shared climate
    coordinator and exposed as a single entity named after the device.
    """

    _attr_name = None
    _attr_device_class = BinarySensorDeviceClass.HEAT

    def __init__(
        self,
        coordinator: LdCoordinator[LdClimateDevice],
        device: LdClimateDevice,
        runtime: LifedomusRuntimeData,
    ) -> None:
        """Initialize the heat demand entity."""
        super().__init__(coordinator, device, runtime)
        self._attr_unique_id = device.device_key
        self._apply_device_snapshot(device)

    @override
    def _apply_device_snapshot(self, device: LdClimateDevice) -> None:
        """Copy the heat demand flag from the snapshot."""
        self._attr_is_on = device.is_heating


class LifedomusAlarmBinarySensor(LifedomusEntity[LdAlarmDevice], BinarySensorEntity):
    """Alarm boolean state as a binary sensor.

    Active states with details expose them in the 'items' attribute: the fault
    objects of the warnings tied to a fault label, or the unacknowledged alarm
    history entries. The alarm coordinator fetches them with the state.
    """

    entity_description: LdAlarmBinarySensorEntityDescription

    def __init__(
        self,
        coordinator: LdCoordinator[LdAlarmDevice],
        device: LdAlarmDevice,
        runtime: LifedomusRuntimeData,
        description: LdAlarmBinarySensorEntityDescription,
    ) -> None:
        """Initialize the alarm boolean entity."""
        super().__init__(coordinator, device, runtime)
        self.entity_description = description
        self._attr_unique_id = f"{device.device_key}::{description.key}"
        self._apply_device_snapshot(device)

    @override
    def _apply_device_snapshot(self, device: LdAlarmDevice) -> None:
        """Copy the boolean state and its detail items from the snapshot."""
        self._attr_is_on = device.bool_states.get(self.entity_description.key)
        self._attr_extra_state_attributes = (
            {}
            if (items := device.items.get(self.entity_description.key)) is None
            else {"items": items}
        )


class LifedomusSystemVariableBinarySensor(
    LifedomusSystemVariableEntity, BinarySensorEntity
):
    """Boolean system variable of the hub."""

    def __init__(self, runtime: LifedomusRuntimeData, variable_key: str) -> None:
        """Initialize the entity and apply the configured device class."""
        super().__init__(runtime, variable_key)
        if isinstance(self._config.sensor_class, BinarySensorDeviceClass):
            self._attr_device_class = self._config.sensor_class

    @override
    def _apply_value(self, value: SystemVariableValue) -> None:
        """Accept boolean values only; anything else leaves the state unknown."""
        self._attr_is_on = value if isinstance(value, bool) else None


async def async_setup_entry(
    hass: HomeAssistant,
    entry: LifedomusConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the Lifedomus binary_sensor platform from a config entry."""
    runtime = entry.runtime_data
    async_add_entities(
        [
            *async_track_device_entities(
                entry,
                runtime.detector,
                async_add_entities,
                lambda device: (
                    LifedomusBinarySensor(runtime.detector, device, runtime),
                ),
            ),
            *async_track_device_entities(
                entry,
                runtime.alarm,
                async_add_entities,
                lambda device: (
                    LifedomusAlarmBinarySensor(
                        runtime.alarm, device, runtime, description
                    )
                    for description in ALARM_BOOL_STATES.values()
                    if description.key in device.bool_states
                ),
            ),
            *async_track_device_entities(
                entry,
                runtime.climate,
                async_add_entities,
                lambda device: (
                    (
                        LifedomusHeatingDemandBinarySensor(
                            runtime.climate, device, runtime
                        ),
                    )
                    if device.device_clsid == LD_DEVICE_TYPE_FLOOR_HEATING
                    else ()
                ),
            ),
            *(
                LifedomusSystemVariableBinarySensor(runtime, variable_key)
                for variable_key, config in LD_CLSID_SYSTEM_VARIABLES.items()
                if config.value_type is bool
            ),
        ]
    )
