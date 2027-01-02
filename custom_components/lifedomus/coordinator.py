"""Data update coordinator for Lifedomus integration.

This module provides a generic coordinator for managing device data updates
from the Lifedomus API, supporting different device categories through
configurable SOAP actions and parsing functions.
"""

from collections.abc import Callable, Iterable
from dataclasses import Field, dataclass
from datetime import timedelta
import logging
from typing import Any, ClassVar, Protocol, override
from xml.etree.ElementTree import Element

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    LifedomusApi,
    LifedomusApiError,
    LifedomusAuthError,
    LifedomusIdentityError,
)
from .const import LD_POLL_INTERVAL_S
from .repairs import (
    LifedomusIdentityIssue,
    async_create_identity_issue,
    async_delete_identity_issue,
)

_LOGGER = logging.getLogger(__name__)


class LdDeviceSnapshot(Protocol):
    """Fields shared by every parsed device snapshot.

    Snapshots are dataclasses so that diagnostics can serialize them with asdict().
    """

    __dataclass_fields__: ClassVar[dict[str, Field[Any]]]
    device_key: str
    device_clsid: str
    label: str
    room_label: str


@dataclass(frozen=True, slots=True)
class LdCoordinatorConfig[TDev: LdDeviceSnapshot]:
    """Static description of a device category handled by LdCoordinator.

    Attributes:
        name: Human-readable coordinator name for logs/HA.
        category_clsid: Category CLSID used by Mobile/GetDevicesFromCatg.
        parse_device: Callable converting a <device> XML element with a device key to a snapshot.
        list_namespace: SOAP namespace used for listing devices (defaults to 'Mobile').
        list_action: SOAP action used for listing devices (defaults to 'GetDevicesFromCatg').
        state_namespace: SOAP namespace used to fetch a single device (defaults to 'Mobile').
        state_action: SOAP action used to fetch a single device (defaults to 'GetDeviceState').
    """

    name: str
    category_clsid: str
    parse_device: Callable[[LifedomusApi, Element], TDev]
    list_namespace: str = "Mobile"
    list_action: str = "GetDevicesFromCatg"
    state_namespace: str = "Mobile"
    state_action: str = "GetDeviceState"


class LdCoordinator[TDev: LdDeviceSnapshot](DataUpdateCoordinator[dict[str, TDev]]):
    """Generic DataUpdateCoordinator for one Lifedomus device category."""

    # Coordinators are always created with their config entry.
    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        api: LifedomusApi,
        entry: ConfigEntry,
        config: LdCoordinatorConfig[TDev],
    ) -> None:
        """Initialize the coordinator for the configured category."""
        super().__init__(
            hass,
            logger=_LOGGER,
            name=config.name,
            config_entry=entry,
            update_interval=timedelta(seconds=LD_POLL_INTERVAL_S),
        )
        self.api = api
        self._cfg = config

    async def async_fetch_device_snapshot(self, device_key: str) -> TDev | None:
        """Fetch and enrich a single device snapshot using the configured state action."""
        try:
            returns = await self.api.async_request(
                namespace=self._cfg.state_namespace,
                action=self._cfg.state_action,
                params={"device_key": device_key},
            )
        except LifedomusApiError as err:
            _LOGGER.debug("Failed to fetch device %s: %s", device_key, err)
            return None
        for parsed in self._parse_devices(returns):
            if parsed.device_key == device_key:
                return await self._async_enrich(parsed)
        return None

    @override
    async def _async_update_data(self) -> dict[str, TDev]:
        """Fetch, parse and enrich devices using the configured list action."""
        try:
            returns = await self.api.async_request(
                namespace=self._cfg.list_namespace,
                action=self._cfg.list_action,
                params={"category_clsid": self._cfg.category_clsid},
            )
        except LifedomusAuthError as err:
            raise ConfigEntryAuthFailed(err) from err
        except LifedomusIdentityError as err:
            async_create_identity_issue(
                self.hass, self.config_entry, LifedomusIdentityIssue.CERTIFICATE
            )
            raise UpdateFailed(
                f"Identity of the gateway changed while fetching {self._cfg.category_clsid}"
            ) from err
        except LifedomusApiError as err:
            raise UpdateFailed(
                f"Failed to fetch Lifedomus category {self._cfg.category_clsid}: {err}"
            ) from err
        async_delete_identity_issue(
            self.hass, self.config_entry, LifedomusIdentityIssue.CERTIFICATE
        )
        return {
            parsed.device_key: await self._async_enrich(parsed)
            for parsed in self._parse_devices(returns)
        }

    async def _async_enrich(self, device: TDev) -> TDev:
        """Return the snapshot completed with data from additional requests.

        Called for every parsed snapshot, on full and single device refreshes.
        The snapshot is returned unchanged unless a subclass overrides it.
        """
        return device

    def _parse_devices(self, returns: list[Element]) -> Iterable[TDev]:
        """Yield the snapshots of the devices of a response.

        Devices are the <device> children of the <return> elements, or the
        <return> element itself when it holds the device fields inline
        (GetDeviceState). Elements without device key are skipped.
        """
        for ret in returns:
            for dev_el in ret.findall("device") or (ret,):
                if self.api.txt("device_key", dev_el):
                    yield self._cfg.parse_device(self.api, dev_el)
