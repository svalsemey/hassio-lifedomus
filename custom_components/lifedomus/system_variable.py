"""System variable coordinator for Lifedomus.

Reads the variables of the hub through State/GetNewValue, one request each, for
the enabled entities only.
"""

import logging
from typing import override

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .api import (
    LifedomusApi,
    LifedomusApiError,
    LifedomusRequestError,
    LifedomusTimeoutError,
    SystemVariableValue,
)
from .const import CONF_SITE_KEY
from .coordinator import LifedomusCoordinator

_LOGGER = logging.getLogger(__name__)


class LifedomusSystemVariableCoordinator(LifedomusCoordinator[SystemVariableValue]):
    """Coordinator for the system variables, keyed by CLSID.

    Each entity gives the key of its variable as its context. A variable the
    gateway cannot give is missing from the data.
    """

    def __init__(
        self, hass: HomeAssistant, api: LifedomusApi, entry: ConfigEntry
    ) -> None:
        """Initialize the coordinator without any unreadable variable reported."""
        super().__init__(hass, api, entry, "Lifedomus system variable coordinator")
        self._unreadable_keys: set[str] = set()

    async def _async_fetch(self, variable_key: str) -> SystemVariableValue:
        """Return the value of a variable, None when it cannot be interpreted."""
        return await self.api.async_get_system_variable(
            site_key=self.config_entry.data[CONF_SITE_KEY], variable_key=variable_key
        )

    async def async_refresh_variable(self, variable_key: str) -> None:
        """Read a variable again and publish it, unless no entity shows it.

        A variable that cannot be read keeps its value until the next poll.
        After a failed poll, every variable is read instead: the gateway answers
        again, and another poll may not be scheduled.
        """
        if variable_key not in self.async_contexts():
            return
        if not self.last_update_success:
            await self.async_refresh()
            return
        changed_keys = self._changed_keys
        try:
            value = await self._async_fetch(variable_key)
        except LifedomusApiError as err:
            _LOGGER.debug("Failed to fetch system variable %s: %s", variable_key, err)
            return
        self._async_set_item(variable_key, value, changed_keys)

    @override
    async def _async_poll(self) -> dict[str, SystemVariableValue]:
        """Read the variable of each entity, one after the other.

        A variable that the gateway refuses or leaves unanswered does not affect
        the others, and is logged once until it is readable again. A second one
        without answer ends the poll, since the gateway may not answer any.
        """
        values: dict[str, SystemVariableValue] = {}
        unanswered = False
        for variable_key in sorted(self.async_contexts()):
            # What was read before this request is older than its answer.
            self._changed_keys.discard(variable_key)
            try:
                values[variable_key] = await self._async_fetch(variable_key)
            except LifedomusRequestError as err:
                if isinstance(err, LifedomusTimeoutError):
                    if unanswered:
                        raise
                    unanswered = True
                if variable_key not in self._unreadable_keys:
                    self._unreadable_keys.add(variable_key)
                    _LOGGER.warning(
                        "Failed to fetch system variable %s: %s", variable_key, err
                    )
            else:
                self._unreadable_keys.discard(variable_key)
        # A variable missing from the values may have been read by a later request.
        return values | {
            key: self.data[key] for key in self._changed_keys & self.data.keys()
        }
