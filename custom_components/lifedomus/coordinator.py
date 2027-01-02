"""Data update coordinators for the Lifedomus integration.

This module provides the coordinator polling the gateway, and its generic
version for the devices of a category, supporting the different categories
through configurable SOAP actions and parsing functions.
"""

from abc import ABC, abstractmethod
from collections import Counter
from collections.abc import Callable, Generator, Iterable
from contextlib import contextmanager
from dataclasses import Field, dataclass
from datetime import timedelta
import logging
from typing import Any, ClassVar, Protocol, override
from xml.etree.ElementTree import Element

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    LifedomusApi,
    LifedomusApiError,
    LifedomusAuthError,
    LifedomusIdentityError,
)
from .const import CONF_HOST, LD_POLL_INTERVAL_S
from .failures import failure_translation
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


class LifedomusCoordinator[TItem](DataUpdateCoordinator[dict[str, TItem]], ABC):
    """Coordinator polling items that are also read one by one between two polls.

    Subclasses read every item in _async_poll(). An item read on its own by a
    request begun since the start of a poll is newer than what this poll returns,
    and is kept.
    """

    # Coordinators are always created with their config entry.
    config_entry: ConfigEntry

    def __init__(
        self, hass: HomeAssistant, api: LifedomusApi, entry: ConfigEntry, name: str
    ) -> None:
        """Initialize the coordinator without any item."""
        super().__init__(
            hass,
            logger=_LOGGER,
            name=name,
            config_entry=entry,
            update_interval=timedelta(seconds=LD_POLL_INTERVAL_S),
        )
        self.api = api
        # The platforms read the items even when the first poll fails.
        self.data = {}
        # Keys of the items changed since the start of the last poll. Each poll
        # starts a new set: a read begun before it marks the former one.
        self._changed_keys: set[str] = set()

    @callback
    def _async_set_item(self, key: str, item: TItem, changed_keys: set[str]) -> None:
        """Publish an item read on its own.

        changed_keys is the set of changed keys when the request began. Unlike
        async_set_updated_data(), this does not postpone the next poll, nor make
        the other items available again after a failed one.
        """
        changed_keys.add(key)
        self.data = {**self.data, key: item}
        self.async_update_listeners()

    @abstractmethod
    async def _async_poll(self) -> dict[str, TItem]:
        """Read every item from the gateway."""

    @override
    async def _async_update_data(self) -> dict[str, TItem]:
        """Poll the items, keeping those changed while the poll was running."""
        self._changed_keys = set()
        try:
            items = await self._async_poll()
        except LifedomusAuthError as err:
            raise ConfigEntryAuthFailed(
                **failure_translation(err, self.config_entry.data[CONF_HOST])
            ) from err
        except LifedomusIdentityError as err:
            async_create_identity_issue(
                self.hass, self.config_entry, LifedomusIdentityIssue.CERTIFICATE
            )
            raise UpdateFailed(
                **failure_translation(err, self.config_entry.data[CONF_HOST])
            ) from err
        except LifedomusApiError as err:
            raise UpdateFailed(
                **failure_translation(err, self.config_entry.data[CONF_HOST])
            ) from err
        async_delete_identity_issue(
            self.hass, self.config_entry, LifedomusIdentityIssue.CERTIFICATE
        )
        return items | {
            key: self.data[key]
            for key in self._changed_keys & items.keys() & self.data.keys()
        }


class LdCoordinator[TDev: LdDeviceSnapshot](LifedomusCoordinator[TDev]):
    """Generic coordinator for one Lifedomus device category."""

    def __init__(
        self,
        hass: HomeAssistant,
        api: LifedomusApi,
        entry: ConfigEntry,
        config: LdCoordinatorConfig[TDev],
    ) -> None:
        """Initialize the coordinator for the configured category."""
        super().__init__(hass, api, entry, config.name)
        self._cfg = config
        # Running commands per device, and commands begun since the setup.
        self._commands: Counter[str] = Counter()
        self._begun_commands: Counter[str] = Counter()

    @contextmanager
    def async_command(self, device_key: str) -> Generator[None]:
        """Keep the snapshot of a device until the end of a command.

        The polls and refreshes overlapping the command may have read the device
        before it, or halfway when it takes several actions: its entity would
        leave the state it expects for a former or partial one.
        """
        self._commands[device_key] += 1
        self._begun_commands[device_key] += 1
        self._changed_keys.add(device_key)
        try:
            yield
        finally:
            self._commands[device_key] -= 1

    async def async_refresh_device(self, device_key: str) -> bool:
        """Read a device again through the state action and publish its snapshot.

        Return False when a command on the device overlaps the refresh, which must
        then be asked again. A device that cannot be read keeps its snapshot until
        the next poll. After a failed poll, the whole category is polled instead:
        the gateway answers again, and another poll may not be scheduled.
        """
        if self._commands[device_key]:
            return False
        if not self.last_update_success:
            # The poll keeps the snapshot of a device commanded meanwhile.
            await self.async_refresh()
            return True
        begun_commands = self._begun_commands[device_key]
        changed_keys = self._changed_keys
        try:
            device = await self._async_read_device(device_key)
        except LifedomusApiError as err:
            _LOGGER.debug("Failed to fetch device %s: %s", device_key, err)
            return True
        if self._begun_commands[device_key] != begun_commands:
            # The device may have been read before this command.
            return False
        # A poll may have removed the device meanwhile.
        if device is not None and device_key in self.data:
            self._async_set_item(device_key, device, changed_keys)
        return True

    async def _async_read_device(self, device_key: str) -> TDev | None:
        """Return the snapshot of a device, None when the gateway does not give it."""
        returns = await self.api.async_request(
            namespace=self._cfg.state_namespace,
            action=self._cfg.state_action,
            params={"device_key": device_key},
        )
        for parsed in self._parse_devices(returns):
            if parsed.device_key == device_key:
                return await self._async_enrich(parsed)
        return None

    @override
    async def _async_poll(self) -> dict[str, TDev]:
        """Fetch, parse and enrich devices using the configured list action."""
        self._changed_keys.update(+self._commands)
        returns = await self.api.async_request(
            namespace=self._cfg.list_namespace,
            action=self._cfg.list_action,
            params={"category_clsid": self._cfg.category_clsid},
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
