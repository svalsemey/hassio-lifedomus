"""Alarm shared coordinator and models for Lifedomus.

Parses alarm devices (category CLSID-DEVC-S-PR) and exposes a snapshot
containing boolean states, operating mode, and zone list with labels. Also
describes the alarm boolean states exposed as binary sensors.
"""

from dataclasses import dataclass
import logging
from typing import Final
from xml.etree.ElementTree import Element

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory

from .api import LifedomusApi, parse_bool
from .const import (
    LD_LABEL_FAULT_BATTERY,
    LD_LABEL_FAULT_INHIBITION,
    LD_LABEL_FAULT_INTRUSION,
    LD_LABEL_FAULT_IP,
    LD_LABEL_FAULT_MONITORING,
    LD_LABEL_FAULT_POWER,
    LD_LABEL_FAULT_SELFPROTECTION,
    LD_LABEL_FAULT_TECHNICAL,
    LD_PROP_ALARM_EVENTS_ACKNOWLEDGE,
    LD_PROP_ALARM_OPERATINGMODE,
    LD_PROP_ALARM_ZONE_SW,
    LD_STATE_ALARM_ALERT_DELAYED,
    LD_STATE_ALARM_ALERT_SILENT,
    LD_STATE_ALARM_INTRUSION,
    LD_STATE_ALARM_OPERATINGMODE,
    LD_STATE_ALARM_WARN_BATTERY,
    LD_STATE_ALARM_WARN_EVENTS_UNACKNOWLEDGED,
    LD_STATE_ALARM_WARN_INHIBITED,
    LD_STATE_ALARM_WARN_MONITORING,
    LD_STATE_ALARM_WARN_OPENENTRANCES,
    LD_STATE_ALARM_WARN_POWER,
    LD_STATE_ALARM_WARN_REMOTE_COMMUNICATION,
    LD_STATE_ALARM_WARN_REMOTE_MONITORING,
    LD_STATE_ALARM_WARN_REMOVAL,
    LD_STATE_ALARM_WARN_SIM,
    LD_STATE_ALARM_WARN_TAMPERING,
    LD_STATE_ALARM_WARN_TECHNICALFAULT,
    LD_STATE_ALARM_WARN_VIDEO_LINK,
    LD_STATE_ALARM_ZONESTATUS,
    LD_STATE_TRIGGERED,
    LdDeviceCategory,
)
from .coordinator import LdCoordinatorConfig
from .helpers import parse_device_identity

# Mapping from FAULT label returned by GetAlarmFaultObjectList to request category.
ALARM_FAULT_LABEL_TO_CATEGORY: Final[dict[str, str]] = {
    LD_LABEL_FAULT_BATTERY: "OTHERS",
    LD_LABEL_FAULT_INHIBITION: "INHIBITIONS",
    LD_LABEL_FAULT_INTRUSION: "OPEN_ENTRANCE",
    LD_LABEL_FAULT_IP: "OTHERS",
    LD_LABEL_FAULT_MONITORING: "OTHERS",
    LD_LABEL_FAULT_POWER: "OTHERS",
    LD_LABEL_FAULT_SELFPROTECTION: "SELF_PROTECTIONS",
    LD_LABEL_FAULT_TECHNICAL: "OTHERS",
}

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class LdAlarmBinarySensorEntityDescription(BinarySensorEntityDescription):
    """Describe an alarm boolean state exposed as a binary sensor.

    The key is the state CLSID. fault_label is the FAULT label whose objects
    are exposed while the state is active, or None.
    """

    fault_label: str | None = None


# Alarm boolean states exposed as binary sensors, keyed by state CLSID.
# Warning states describe the health of the alarm system and are diagnostic.
ALARM_BOOL_STATES: Final[dict[str, LdAlarmBinarySensorEntityDescription]] = {
    description.key: description
    for description in (
        LdAlarmBinarySensorEntityDescription(
            key=LD_STATE_ALARM_ALERT_DELAYED,
            translation_key="state_alarm_alert_delayed",
        ),
        LdAlarmBinarySensorEntityDescription(
            key=LD_STATE_ALARM_ALERT_SILENT,
            translation_key="state_alarm_alert_silent",
        ),
        LdAlarmBinarySensorEntityDescription(
            key=LD_STATE_ALARM_INTRUSION,
            translation_key="state_alarm_intrusion",
        ),
        LdAlarmBinarySensorEntityDescription(
            key=LD_STATE_ALARM_WARN_BATTERY,
            translation_key="state_alarm_warn_battery",
            device_class=BinarySensorDeviceClass.BATTERY,
            entity_category=EntityCategory.DIAGNOSTIC,
            fault_label=LD_LABEL_FAULT_BATTERY,
        ),
        LdAlarmBinarySensorEntityDescription(
            key=LD_STATE_ALARM_WARN_EVENTS_UNACKNOWLEDGED,
            translation_key="state_alarm_warn_event_unacknowledged",
            device_class=BinarySensorDeviceClass.PROBLEM,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
        LdAlarmBinarySensorEntityDescription(
            key=LD_STATE_ALARM_WARN_INHIBITED,
            translation_key="state_alarm_warn_products_inhibited",
            entity_category=EntityCategory.DIAGNOSTIC,
            fault_label=LD_LABEL_FAULT_INHIBITION,
        ),
        LdAlarmBinarySensorEntityDescription(
            key=LD_STATE_ALARM_WARN_MONITORING,
            translation_key="state_alarm_warn_monitoring",
            device_class=BinarySensorDeviceClass.PROBLEM,
            entity_category=EntityCategory.DIAGNOSTIC,
            fault_label=LD_LABEL_FAULT_MONITORING,
        ),
        LdAlarmBinarySensorEntityDescription(
            key=LD_STATE_ALARM_WARN_OPENENTRANCES,
            translation_key="state_alarm_warn_entrances_open",
            device_class=BinarySensorDeviceClass.OPENING,
            entity_category=EntityCategory.DIAGNOSTIC,
            fault_label=LD_LABEL_FAULT_INTRUSION,
        ),
        LdAlarmBinarySensorEntityDescription(
            key=LD_STATE_ALARM_WARN_POWER,
            translation_key="state_alarm_warn_power",
            device_class=BinarySensorDeviceClass.PROBLEM,
            entity_category=EntityCategory.DIAGNOSTIC,
            fault_label=LD_LABEL_FAULT_POWER,
        ),
        LdAlarmBinarySensorEntityDescription(
            key=LD_STATE_ALARM_WARN_REMOTE_COMMUNICATION,
            translation_key="state_alarm_warn_telecommunication",
            device_class=BinarySensorDeviceClass.PROBLEM,
            entity_category=EntityCategory.DIAGNOSTIC,
            fault_label=LD_LABEL_FAULT_IP,
        ),
        LdAlarmBinarySensorEntityDescription(
            key=LD_STATE_ALARM_WARN_REMOTE_MONITORING,
            translation_key="state_alarm_warn_telemonitoring",
            device_class=BinarySensorDeviceClass.PROBLEM,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
        LdAlarmBinarySensorEntityDescription(
            key=LD_STATE_ALARM_WARN_REMOVAL,
            translation_key="state_alarm_warn_removal_doubt",
            device_class=BinarySensorDeviceClass.TAMPER,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
        LdAlarmBinarySensorEntityDescription(
            key=LD_STATE_ALARM_WARN_SIM,
            translation_key="state_alarm_warn_sim",
            device_class=BinarySensorDeviceClass.PROBLEM,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
        LdAlarmBinarySensorEntityDescription(
            key=LD_STATE_ALARM_WARN_TAMPERING,
            translation_key="state_alarm_warn_self_protection",
            device_class=BinarySensorDeviceClass.TAMPER,
            entity_category=EntityCategory.DIAGNOSTIC,
            fault_label=LD_LABEL_FAULT_SELFPROTECTION,
        ),
        LdAlarmBinarySensorEntityDescription(
            key=LD_STATE_ALARM_WARN_TECHNICALFAULT,
            translation_key="state_alarm_warn_fault_technical",
            device_class=BinarySensorDeviceClass.PROBLEM,
            entity_category=EntityCategory.DIAGNOSTIC,
            fault_label=LD_LABEL_FAULT_TECHNICAL,
        ),
        LdAlarmBinarySensorEntityDescription(
            key=LD_STATE_ALARM_WARN_VIDEO_LINK,
            translation_key="state_alarm_warn_link_video",
            device_class=BinarySensorDeviceClass.PROBLEM,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
        LdAlarmBinarySensorEntityDescription(
            key=LD_STATE_TRIGGERED,
            translation_key="state_triggered",
        ),
    )
}


@dataclass(slots=True)
class AlarmZone:
    """Represent a single alarm zone entry."""

    index: int
    label: str
    enabled: bool | None


@dataclass(slots=True)
class LdAlarmDevice:
    """Container for a parsed Lifedomus alarm device."""

    device_key: str
    device_clsid: str
    label: str
    room_label: str

    # Boolean states mapping: state_clsid -> bool|None
    bool_states: dict[str, bool | None]
    # Operating mode text (e.g., STOP)
    operating_mode: str | None

    # Zones exposed by CLSID-STATE-ALARM-ZONESTATUS
    zones: list[AlarmZone]

    # Related properties for actions
    prop_operating_mode: str | None
    prop_zone_sw: str | None
    prop_ack_events: str | None


def _parse_alarm_zone_status(api: LifedomusApi, st_el: Element) -> list[AlarmZone]:
    """Parse the zones of a ZONESTATUS state; values without numeric index are skipped."""
    return [
        AlarmZone(
            index=int(index),
            label=api.txt_path(v_el, "label") or f"Zone {index}",
            enabled=parse_bool(api.txt_path(v_el, "value")),
        )
        for v_el in st_el.findall("./values/value")
        if (index := api.txt_path(v_el, "index")) and index.isdigit()
    ]


def _parse_alarm_states(
    api: LifedomusApi, dev_el: Element
) -> tuple[dict[str, bool | None], str | None, list[AlarmZone]]:
    """Parse boolean states, operating mode and zones, sorted by index."""
    bool_states: dict[str, bool | None] = {}
    operating_mode: str | None = None
    zones: list[AlarmZone] = []

    for st_el in dev_el.findall("./states/state"):
        st_clsid = api.txt("state_clsid", st_el)
        if st_clsid in ALARM_BOOL_STATES:
            bool_states[st_clsid] = parse_bool(
                api.txt_path(st_el, "./values/value/value")
            )
        elif st_clsid == LD_STATE_ALARM_OPERATINGMODE:
            operating_mode = api.txt_path(st_el, "./values/value/value")
        elif st_clsid == LD_STATE_ALARM_ZONESTATUS:
            zones.extend(_parse_alarm_zone_status(api, st_el))

    zones.sort(key=lambda z: z.index)
    return bool_states, operating_mode, zones


def _parse_alarm_device_element(api: LifedomusApi, dev_el: Element) -> LdAlarmDevice:
    """Parse a <device> element into an LdAlarmDevice snapshot."""
    props = {
        api.txt("prop_clsid", action_el)
        for action_el in dev_el.findall("./actions/action")
    }
    bool_states, operating_mode, zones = _parse_alarm_states(api, dev_el)
    return LdAlarmDevice(
        **parse_device_identity(api, dev_el),
        bool_states=bool_states,
        operating_mode=operating_mode,
        zones=zones,
        prop_operating_mode=(
            LD_PROP_ALARM_OPERATINGMODE
            if LD_PROP_ALARM_OPERATINGMODE in props
            else None
        ),
        prop_zone_sw=LD_PROP_ALARM_ZONE_SW if LD_PROP_ALARM_ZONE_SW in props else None,
        prop_ack_events=(
            LD_PROP_ALARM_EVENTS_ACKNOWLEDGE
            if LD_PROP_ALARM_EVENTS_ACKNOWLEDGE in props
            else None
        ),
    )


ALARM_COORDINATOR_CONFIG: Final[LdCoordinatorConfig[LdAlarmDevice]] = (
    LdCoordinatorConfig(
        name="Lifedomus alarm coordinator",
        category_clsid=LdDeviceCategory.SURVEILLANCE_PROTECTION,
        parse_device=_parse_alarm_device_element,
    )
)
