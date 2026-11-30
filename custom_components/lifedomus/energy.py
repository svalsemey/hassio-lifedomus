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

    async def _async_enrich(self, meter: LdEnergyMeter) -> LdEnergyMeter:
        """Return the meter completed with its totals, unchanged when unsupported or on failure."""
        if meter.device_clsid != LD_DEVICE_TYPE_HEATING_MANAGER:
            return meter
        try:
            data = await self.api.async_get_total_data_value(
                site_key=self.config_entry.data[CONF_SITE_KEY],
                device_key=meter.device_key,
            )
        except LifedomusApiError as err:
            _LOGGER.debug(
                "Failed to fetch energy data for %s: %s", meter.device_key, err
            )
            return meter
        return replace(
            meter,
            total_value=data["value"],
            total_value_reset=data["value_reset"],
            date=data["date"],
            date_reset=data["date_reset"],
        )

    @override
    async def _async_update_data(self) -> dict[str, LdEnergyMeter]:
        """Fetch the device list and enrich heating managers."""
        devices = await super()._async_update_data()
        return {key: await self._async_enrich(meter) for key, meter in devices.items()}

    @override
    async def async_fetch_device_snapshot(
        self, device_key: str
    ) -> LdEnergyMeter | None:
        """Fetch a single meter snapshot with its totals."""
        stub = await super().async_fetch_device_snapshot(device_key)
        return None if stub is None else await self._async_enrich(stub)
