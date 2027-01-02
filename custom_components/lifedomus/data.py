"""Runtime data attached to a Lifedomus config entry."""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry

from .api import LifedomusApi
from .coordinator import LdCoordinator

if TYPE_CHECKING:
    from .alarm import LifedomusAlarmCoordinator
    from .binary_sensor import LdDetectorDevice
    from .button import LdPushButtonDevice
    from .climate import LdClimateDevice
    from .cover import LdCoverDevice
    from .energy import LifedomusEnergyCoordinator
    from .light import LdLightDevice
    from .monitor import LifedomusMonitor
    from .sensor import LdRawSensor
    from .system_variable import LifedomusSystemVariableCoordinator


@dataclass(frozen=True, slots=True, kw_only=True)
class LifedomusRuntimeData:
    """Objects shared by the platforms of one config entry.

    Coordinators are created once during entry setup, so every platform and the
    push monitor work on the same instances.
    """

    api: LifedomusApi
    uuid: str
    # None when the gateway does not give it.
    version: str | None
    hub_device_id: str
    alarm_code: str
    monitor: LifedomusMonitor
    alarm: LifedomusAlarmCoordinator
    climate: LdCoordinator[LdClimateDevice]
    cover: LdCoordinator[LdCoverDevice]
    detector: LdCoordinator[LdDetectorDevice]
    energy: LifedomusEnergyCoordinator
    light: LdCoordinator[LdLightDevice]
    push_button: LdCoordinator[LdPushButtonDevice]
    sensor: LdCoordinator[LdRawSensor]
    system_variables: LifedomusSystemVariableCoordinator

    @property
    def coordinators(self) -> tuple[LdCoordinator[Any], ...]:
        """Return every device coordinator, in a stable order."""
        return (
            self.alarm,
            self.climate,
            self.cover,
            self.detector,
            self.energy,
            self.light,
            self.push_button,
            self.sensor,
        )


type LifedomusConfigEntry = ConfigEntry[LifedomusRuntimeData]
