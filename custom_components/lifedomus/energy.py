"""Energy meter coordinator and models for Lifedomus.

Parses energy meter devices (category CLSID-DEVC-M-CP) and enriches heating
managers with the totals returned by Mobile/GetTotalDataValue.
"""

from dataclasses import dataclass, replace
import logging
from typing import Final, override
from xml.etree.ElementTree import Element

from .api import LifedomusApi, LifedomusApiError
from .const import CONF_SITE_KEY, LD_DEVICE_TYPE_HEATING_MANAGER, LdDeviceCategory
from .coordinator import LdCoordinator, LdCoordinatorConfig
from .helpers import parse_device_identity

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class LdEnergyMeter:
    """Container for a parsed Lifedomus energy meter device."""

    device_key: str
    device_clsid: str
    label: str
    room_label: str
    total_value: float | None = None
    total_value_reset: float | None = None
    date: str | None = None
    date_reset: str | None = None


def _parse_energy_device_element(api: LifedomusApi, dev_el: Element) -> LdEnergyMeter:
    """Parse a <device> element into a meter snapshot without totals.

    Totals are fetched separately by the coordinator through GetTotalDataValue.
    """
    return LdEnergyMeter(**parse_device_identity(api, dev_el))


ENERGY_COORDINATOR_CONFIG: Final[LdCoordinatorConfig[LdEnergyMeter]] = (
    LdCoordinatorConfig(
        name="Lifedomus energy coordinator",
        category_clsid=LdDeviceCategory.MEASURE_CONSUMPTION,
        parse_device=_parse_energy_device_element,
    )
)


class LifedomusEnergyCoordinator(LdCoordinator[LdEnergyMeter]):
    """Coordinator for energy meters, enriching heating managers with their totals."""

    @override
    async def _async_enrich(self, device: LdEnergyMeter) -> LdEnergyMeter:
        """Return the meter completed with its totals, unchanged when unsupported or on failure."""
        if device.device_clsid != LD_DEVICE_TYPE_HEATING_MANAGER:
            return device
        try:
            data = await self.api.async_get_total_data_value(
                site_key=self.config_entry.data[CONF_SITE_KEY],
                device_key=device.device_key,
            )
        except LifedomusApiError as err:
            _LOGGER.debug(
                "Failed to fetch energy data for %s: %s", device.device_key, err
            )
            return device
        return replace(
            device,
            total_value=data["value"],
            total_value_reset=data["value_reset"],
            date=data["date"],
            date_reset=data["date_reset"],
        )
