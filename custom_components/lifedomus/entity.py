"""Base entities for the Lifedomus integration."""

from abc import abstractmethod
from collections.abc import Callable, Iterable
import logging
from typing import override

from homeassistant.const import EntityCategory
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import (
    LifedomusApiError,
    LifedomusAuthError,
    LifedomusIdentityError,
    SystemVariableValue,
)
from .const import CONF_HOST, DOMAIN, LD_CLSID_SYSTEM_VARIABLES
from .coordinator import LdCoordinator, LdDeviceSnapshot
from .data import LifedomusConfigEntry, LifedomusRuntimeData
from .failures import failure_translation
from .helpers import build_device_info
from .repairs import LifedomusIdentityIssue, async_create_identity_issue
from .system_variable import LifedomusSystemVariableCoordinator

_LOGGER = logging.getLogger(__name__)


class LifedomusEntity[TDev: LdDeviceSnapshot](CoordinatorEntity[LdCoordinator[TDev]]):
    """Entity bound to one device snapshot of a Lifedomus coordinator.

    Subclasses exposing state copy the snapshot into entity attributes in
    _apply_device_snapshot(); they call it once at the end of their constructor
    and it runs again on every new snapshot of their device.
    """

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: LdCoordinator[TDev],
        device: TDev,
        runtime: LifedomusRuntimeData,
    ) -> None:
        """Initialize the entity and link its device to the hub."""
        super().__init__(coordinator)
        self._device_key = device.device_key
        # Snapshot held by the entity attributes, None when it must be restored.
        self._applied_device: TDev | None = device
        self._attr_device_info = build_device_info(
            device, via_device_id=runtime.hub_device_id
        )

    @property
    @override
    def available(self) -> bool:
        """Return False when the last refresh failed or the device left the gateway."""
        return super().available and self._device_key in self.coordinator.data

    @property
    def device(self) -> TDev | None:
        """Return the current snapshot of the device, if still known."""
        return self.coordinator.data.get(self._device_key)

    def _apply_device_snapshot(self, device: TDev) -> None:
        """Copy the snapshot into entity attributes."""

    @callback
    @override
    def _handle_coordinator_update(self) -> None:
        """Apply the snapshot of the device, if it is new, and publish the state.

        The coordinator notifies the changes of every device of the category: a
        snapshot already applied would undo the optimistic state of a command.
        """
        if (device := self.device) is not None and device is not self._applied_device:
            self._applied_device = device
            self._apply_device_snapshot(device)
        super()._handle_coordinator_update()

    async def _async_execute_action(
        self, prop_clsid: str, action_clsid: str, descriptor: str | None = None
    ) -> None:
        """Execute a device action.

        Callers publish an optimistic state beforehand; on failure the last
        confirmed snapshot is restored and the error is surfaced to the caller.
        """
        try:
            await self._async_send_action(prop_clsid, action_clsid, descriptor)
        except HomeAssistantError:
            self._applied_device = None
            self._handle_coordinator_update()
            raise

    async def _async_send_action(
        self, prop_clsid: str, action_clsid: str, descriptor: str | None = None
    ) -> None:
        """Send a device action, leaving the published state to the caller."""
        try:
            with self.coordinator.async_command(self._device_key):
                await self.coordinator.api.async_execute_one_action(
                    target_key=self._device_key,
                    prop_clsid=prop_clsid,
                    action_clsid=action_clsid,
                    descriptor=descriptor,
                )
        except LifedomusApiError as err:
            _LOGGER.debug("Action %s failed on %s", action_clsid, self.entity_id)
            entry = self.coordinator.config_entry
            # The message sends the user to the repair or to the password request,
            # which no poll creates when polling is disabled for the entry.
            match err:
                case LifedomusIdentityError():
                    async_create_identity_issue(
                        self.hass, entry, LifedomusIdentityIssue.CERTIFICATE
                    )
                case LifedomusAuthError():
                    entry.async_start_reauth(self.hass)
            raise HomeAssistantError(
                **failure_translation(err, entry.data[CONF_HOST])
            ) from err


@callback
def async_track_device_entities[TDev: LdDeviceSnapshot](
    entry: LifedomusConfigEntry,
    coordinator: LdCoordinator[TDev],
    async_add_entities: AddConfigEntryEntitiesCallback,
    entities_for: Callable[[TDev], Iterable[Entity]],
) -> list[Entity]:
    """Return the entities of the known devices and add those of devices reported later.

    Devices are tracked by key until the entry is unloaded, so the entities of a
    device are created once even if it temporarily disappears from the gateway
    responses.
    """
    known = set(coordinator.data)

    @callback
    def _async_add_new_devices() -> None:
        """Add the entities of the devices reported since the last update."""
        if new_keys := coordinator.data.keys() - known:
            known.update(new_keys)
            async_add_entities(
                entity
                for key in new_keys
                for entity in entities_for(coordinator.data[key])
            )

    entry.async_on_unload(coordinator.async_add_listener(_async_add_new_devices))
    return [
        entity
        for device in coordinator.data.values()
        for entity in entities_for(device)
    ]


class LifedomusSystemVariableEntity(
    CoordinatorEntity[LifedomusSystemVariableCoordinator]
):
    """Hub system variable, available while the gateway gives its value.

    Disabled entities are never added to Home Assistant, so the coordinator does
    not read their variable.
    """

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, runtime: LifedomusRuntimeData, variable_key: str) -> None:
        """Initialize the entity from the system variable configuration."""
        super().__init__(runtime.system_variables, context=variable_key)
        self._variable_key = variable_key
        self._config = LD_CLSID_SYSTEM_VARIABLES[variable_key]

        self._attr_unique_id = f"{runtime.uuid}::system::{variable_key}"
        self._attr_translation_key = self._config.translation_key
        self._attr_entity_registry_enabled_default = self._config.enabled
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, runtime.uuid)})

    @property
    @override
    def available(self) -> bool:
        """Return False when the last poll failed or did not give the variable."""
        return super().available and self._variable_key in self.coordinator.data

    @callback
    @override
    def _handle_coordinator_update(self) -> None:
        """Apply the latest value and publish the state."""
        if self._variable_key in self.coordinator.data:
            self._apply_value(self.coordinator.data[self._variable_key])
        super()._handle_coordinator_update()

    @abstractmethod
    def _apply_value(self, value: SystemVariableValue) -> None:
        """Store the value in the entity attributes, None when it is unusable."""
