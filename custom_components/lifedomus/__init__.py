"""Lifedomus integration setup.

This module runs the background gateway discovery, validates connectivity to
the gateway, registers the hub device, creates the device coordinators shared
by the platforms, starts the push monitor and forwards the config entry to the
platforms.
"""

from typing import Any

from homeassistant.config_entries import SOURCE_INTEGRATION_DISCOVERY
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
)
from homeassistant.helpers import (
    config_validation as cv,
    device_registry as dr,
    discovery_flow,
)
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.typing import ConfigType

from .alarm import ALARM_COORDINATOR_CONFIG, LifedomusAlarmCoordinator
from .api import (
    LifedomusApi,
    LifedomusApiError,
    LifedomusAuthError,
    LifedomusIdentityError,
)
from .binary_sensor import DETECTOR_COORDINATOR_CONFIG
from .button import PUSH_BUTTON_COORDINATOR_CONFIG
from .climate import CLIMATE_COORDINATOR_CONFIG
from .const import (
    CONF_ALARM_CODE,
    CONF_CERTIFICATE_FINGERPRINT,
    CONF_HOST,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_SITE_KEY,
    CONF_USER_KEY,
    DISCOVERY_INTERVAL,
    DOMAIN,
    LD_PORT,
    MANUFACTURER,
    MODEL,
)
from .coordinator import LdCoordinator
from .cover import COVER_COORDINATOR_CONFIG
from .data import LifedomusConfigEntry, LifedomusRuntimeData
from .discovery import async_discover_lifedomus
from .energy import ENERGY_COORDINATOR_CONFIG, LifedomusEnergyCoordinator
from .light import LIGHT_COORDINATOR_CONFIG
from .monitor import LifedomusMonitor
from .repairs import async_create_identity_issue, async_delete_identity_issue
from .sensor import SENSOR_COORDINATOR_CONFIG

# This integration is configured exclusively via config entries (no YAML).
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

_PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CLIMATE,
    Platform.COVER,
    Platform.LIGHT,
    Platform.SENSOR,
    Platform.SWITCH,
]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Discover gateways in the background at start and every DISCOVERY_INTERVAL.

    Each gateway answering the multicast probe is handed to the config flow,
    which skips hosts already used by an entry, moves the entries of a known
    gateway to its new host and offers an unknown gateway for setup.
    """

    async def _async_discover(*_: Any) -> None:
        """Probe the network and start a discovery flow per answering gateway."""
        for device in await async_discover_lifedomus(hass):
            discovery_flow.async_create_flow(
                hass,
                DOMAIN,
                context={"source": SOURCE_INTEGRATION_DISCOVERY},
                data={CONF_HOST: device.host, CONF_NAME: device.name},
            )

    hass.async_create_background_task(_async_discover(), "lifedomus discovery")
    async_track_time_interval(
        hass, _async_discover, DISCOVERY_INTERVAL, cancel_on_shutdown=True
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: LifedomusConfigEntry) -> bool:
    """Set up Lifedomus from a config entry."""
    host: str = entry.data[CONF_HOST]
    api = LifedomusApi(
        hass,
        host,
        certificate_fingerprint=entry.data.get(CONF_CERTIFICATE_FINGERPRINT),
    )

    # Validate connectivity and the identity of the gateway, and retrieve the
    # UUID for stable device identification. Entries without a recorded
    # certificate record the one presented now.
    try:
        if CONF_CERTIFICATE_FINGERPRINT not in entry.data:
            hass.config_entries.async_update_entry(
                entry,
                data={
                    **entry.data,
                    CONF_CERTIFICATE_FINGERPRINT: await api.async_pin_certificate(),
                },
            )
        uuid = await api.async_get_uuid()
    except LifedomusIdentityError as err:
        async_create_identity_issue(hass, entry)
        raise ConfigEntryError(
            translation_domain=DOMAIN,
            translation_key="identity_changed",
            translation_placeholders={"host": host},
        ) from err
    except LifedomusApiError as err:
        raise ConfigEntryNotReady(err) from err
    async_delete_identity_issue(hass, entry)

    try:
        version = await api.async_get_version()
    except LifedomusApiError:
        version = "Unknown"

    api.set_auth_context(
        site_key=entry.data[CONF_SITE_KEY],
        user_key=entry.data[CONF_USER_KEY],
        password=entry.data[CONF_PASSWORD],
    )
    try:
        await api.async_refresh_session()
    except LifedomusAuthError as err:
        raise ConfigEntryAuthFailed(err) from err
    except LifedomusApiError as err:
        raise ConfigEntryNotReady(err) from err

    if (name := entry.data.get(CONF_NAME)) and entry.title != name:
        hass.config_entries.async_update_entry(entry, title=name)

    # Register the gateway as the hub device; child devices link to it through via_device_id.
    hub_device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, uuid)},
        manufacturer=MANUFACTURER,
        model=MODEL,
        name=MODEL,
        sw_version=version,
        hw_version=uuid,
        configuration_url=f"https://{host}:{LD_PORT}/",
    )

    runtime = LifedomusRuntimeData(
        api=api,
        uuid=uuid,
        version=version,
        hub_device_id=hub_device.id,
        site_key=entry.data[CONF_SITE_KEY],
        alarm_code=str(entry.data.get(CONF_ALARM_CODE) or ""),
        monitor=LifedomusMonitor(hass, entry, api, host=host),
        alarm=LifedomusAlarmCoordinator(hass, api, entry, ALARM_COORDINATOR_CONFIG),
        climate=LdCoordinator(hass, api, entry, CLIMATE_COORDINATOR_CONFIG),
        cover=LdCoordinator(hass, api, entry, COVER_COORDINATOR_CONFIG),
        detector=LdCoordinator(hass, api, entry, DETECTOR_COORDINATOR_CONFIG),
        energy=LifedomusEnergyCoordinator(hass, api, entry, ENERGY_COORDINATOR_CONFIG),
        light=LdCoordinator(hass, api, entry, LIGHT_COORDINATOR_CONFIG),
        push_button=LdCoordinator(hass, api, entry, PUSH_BUTTON_COORDINATOR_CONFIG),
        sensor=LdCoordinator(hass, api, entry, SENSOR_COORDINATOR_CONFIG),
    )
    # Sequential refreshes keep the load on the embedded gateway moderate and
    # avoid concurrent session refreshes on the shared API client.
    for coordinator in runtime.coordinators:
        await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = runtime

    # The push monitor starts before the platforms so that notifications
    # arriving during setup already reach the coordinators.
    await runtime.monitor.async_start()
    entry.async_on_unload(runtime.monitor.async_stop)

    await hass.config_entries.async_forward_entry_setups(entry, _PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: LifedomusConfigEntry) -> bool:
    """Unload the platforms; the monitor is stopped by its unload callback."""
    return await hass.config_entries.async_unload_platforms(entry, _PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: LifedomusConfigEntry) -> None:
    """Remove the repair issue left by a removed entry."""
    async_delete_identity_issue(hass, entry)


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: LifedomusConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Allow removing a device that the gateway no longer reports.

    The hub device and devices still present in a coordinator are kept, since
    their entities would be recreated on the next reload.
    """
    runtime = entry.runtime_data
    known = {runtime.uuid}.union(
        *(coordinator.data for coordinator in runtime.coordinators)
    )
    return not any(
        domain == DOMAIN and identifier in known
        for domain, identifier in device_entry.identifiers
    )
