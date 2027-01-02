"""Alarm shared coordinator and models for Lifedomus.

Parses alarm devices (category CLSID-DEVC-S-PR) and exposes a snapshot
containing boolean states, operating mode, zone list with labels, and the
detail items of the active states. Also describes the alarm boolean states
exposed as binary sensors.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
import logging
import re
from typing import Final, override
from xml.etree.ElementTree import Element

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant

from .api import LifedomusApi, LifedomusApiError, parse_bool
from .const import (
    CONF_ALARM_CODE,
    CONF_SITE_KEY,
    LD_DEFAULT_ITEMS_LIMIT,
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
from .coordinator import LdCoordinator, LdCoordinatorConfig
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

# Detail item of an alarm state: fault object or alarm history entry, with
# snake_case keys.
type LdAlarmItem = Mapping[str, str | int | None]

# Boundary between a lowercase letter or digit and an uppercase letter, where
# camelCase field names of the gateway take an underscore.
CAMEL_CASE_BOUNDARY: Final = re.compile(r"([a-z0-9])([A-Z])")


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

    # Detail items of the active states: state_clsid -> items
    items: dict[str, list[LdAlarmItem]] = field(default_factory=dict)

    @property
    def is_panel(self) -> bool:
        """Return True for a panel, which an access code controls.

        The category also holds keypads and status devices, without these actions.
        """
        return any((self.prop_operating_mode, self.prop_zone_sw, self.prop_ack_events))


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


def _parse_alarm_fault_objects(
    returns: list[Element], category: str, reported_labels: set[str]
) -> dict[str, list[LdAlarmItem]]:
    """Group the fault objects of a GetAlarmFaultObjectList response by label.

    Entries labelled for another category are skipped. A fault label unknown to
    the integration is logged once, then remembered in reported_labels: the
    response is read again at every refresh while the fault is active.
    """
    faults: dict[str, list[LdAlarmItem]] = {}
    unknown: set[str] = set()
    for ret in returns:
        label = ret.findtext("label", "").strip()
        if ALARM_FAULT_LABEL_TO_CATEGORY.get(label) == category:
            zone = ret.findtext("zone", "").strip()
            faults.setdefault(label, []).append(
                {
                    "product_id": ret.findtext("productId", "").strip(),
                    "product_name": ret.findtext("productName", "").strip(),
                    "product_type": ret.findtext("productType", "").strip(),
                    "zone": int(zone) if zone.isdigit() else None,
                }
            )
        elif (
            label.startswith("{CLSID-LBL-XXD-FAULTS-")
            and label not in ALARM_FAULT_LABEL_TO_CATEGORY
        ):
            unknown.add(label)
    if unknown := unknown - reported_labels:
        reported_labels.update(unknown)
        _LOGGER.warning(
            "Unknown alarm fault label(s) in category %s: %s",
            category,
            ", ".join(sorted(unknown)),
        )
    return faults


def _parse_alarm_history_objects(returns: list[Element]) -> list[LdAlarmItem]:
    """Convert alarm history entries to dictionaries of their non-empty fields.

    Field names are converted to snake_case. The 'index' field is skipped, since
    the position in the list carries it, and entries without any other field
    are dropped.
    """
    return [
        event
        for ret in returns
        if (
            event := {
                CAMEL_CASE_BOUNDARY.sub(r"\1_\2", child.tag).lower(): value
                for child in ret
                if child.tag != "index" and (value := (child.text or "").strip())
            }
        )
    ]


class LifedomusAlarmCoordinator(LdCoordinator[LdAlarmDevice]):
    """Coordinator for alarm devices, adding the detail items of their active states."""

    def __init__(
        self,
        hass: HomeAssistant,
        api: LifedomusApi,
        entry: ConfigEntry,
        config: LdCoordinatorConfig[LdAlarmDevice],
    ) -> None:
        """Initialize the coordinator without any unknown fault label reported."""
        super().__init__(hass, api, entry, config)
        self._reported_fault_labels: set[str] = set()

    async def _async_request_items(
        self, device_key: str, action: str, category: str
    ) -> list[Element]:
        """Return the entries of an alarm object list.

        Nothing is requested without the alarm access code, and a failed request
        returns no entry.
        """
        if not (access_code := self.config_entry.data.get(CONF_ALARM_CODE)):
            return []
        try:
            return await self.api.async_request(
                namespace="Mobile",
                action=action,
                params={
                    "site_key": self.config_entry.data[CONF_SITE_KEY],
                    "device_key": device_key,
                    "access_code": access_code,
                    "category": category,
                    "rowIndex": 0,
                    "count": LD_DEFAULT_ITEMS_LIMIT,
                },
            )
        except LifedomusApiError as err:
            _LOGGER.debug(
                "Failed to fetch %s (%s) for %s: %s", action, category, device_key, err
            )
            return []

    @override
    async def _async_enrich(self, device: LdAlarmDevice) -> LdAlarmDevice:
        """Return the device with the detail items of its active states.

        Fault objects are requested once per category and dispatched to the
        active warnings by label; the unacknowledged events state receives the
        matching alarm history entries. Items are empty when the access code is
        missing or a request fails.
        """
        fault_labels = {
            key: label
            for key, is_on in device.bool_states.items()
            if is_on and (label := ALARM_BOOL_STATES[key].fault_label)
        }
        faults: dict[str, list[LdAlarmItem]] = {}
        for category in dict.fromkeys(
            ALARM_FAULT_LABEL_TO_CATEGORY[label] for label in fault_labels.values()
        ):
            faults |= _parse_alarm_fault_objects(
                await self._async_request_items(
                    device.device_key, "GetAlarmFaultObjectList", category
                ),
                category,
                self._reported_fault_labels,
            )
        items = {key: faults.get(label, []) for key, label in fault_labels.items()}
        if device.bool_states.get(LD_STATE_ALARM_WARN_EVENTS_UNACKNOWLEDGED):
            items[LD_STATE_ALARM_WARN_EVENTS_UNACKNOWLEDGED] = (
                _parse_alarm_history_objects(
                    await self._async_request_items(
                        device.device_key, "GetAlarmHistoryObjectList", "UNACKNOWLEDGED"
                    )
                )
            )
        return replace(device, items=items)
