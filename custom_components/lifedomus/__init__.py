"""Lifedomus integration setup.

This module runs the background gateway discovery, validates connectivity to
the gateway, registers the hub device, creates the device coordinators shared
by the platforms, starts the push monitor and forwards the config entry to the
platforms.
"""

import logging
from typing import Any

from homeassistant.config_entries import SOURCE_INTEGRATION_DISCOVERY
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import (
    config_validation as cv,
    device_registry as dr,
    discovery_flow,
    entity_registry as er,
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
    CONF_UUID,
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
from .failures import failure_translation
from .helpers import host_of
from .light import LIGHT_COORDINATOR_CONFIG
from .monitor import LifedomusMonitor
from .repairs import (
    LifedomusIdentityIssue,
    async_create_identity_issue,
    async_delete_identity_issue,
)
from .sensor import SENSOR_COORDINATOR_CONFIG
from .system_variable import LifedomusSystemVariableCoordinator

_LOGGER = logging.getLogger(__name__)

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


async def _async_identify_gateway(
    hass: HomeAssistant, entry: LifedomusConfigEntry, api: LifedomusApi
) -> str:
    """Check the identity of the gateway of an entry and return its UUID.

    An entry without a recorded certificate records the one of its gateway on
    first contact. An entry with one follows the gateway presenting it, even
    with another UUID: the user accepted this certificate for a replacement.
    """
    fingerprint = None
    if CONF_CERTIFICATE_FINGERPRINT not in entry.data:
        fingerprint = await api.async_pin_certificate()
    uuid = await api.async_get_uuid()
    if fingerprint is not None:
        if uuid != entry.data[CONF_UUID]:
            raise LifedomusIdentityError(
                f"The gateway at {entry.data[CONF_HOST]} is not the one of the entry"
            )
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_CERTIFICATE_FINGERPRINT: fingerprint}
        )
    elif uuid != entry.data[CONF_UUID]:
        _async_follow_replacement(hass, entry, uuid)
    return uuid


@callback
def _async_follow_replacement(
    hass: HomeAssistant, entry: LifedomusConfigEntry, uuid: str
) -> None:
    """Move an entry to the gateway replacing its own.

    The UUID of the gateway identifies the entry, the hub device and the system
    variables; the keys restored with the backup of the gateway identify every
    other device. Renaming the former keeps their entity ids, settings and
    history, unless the new name is taken. The entries of the sites of a gateway
    share its system variables, hence renamed with the first entry that moves.
    """
    replaced: str = entry.data[CONF_UUID]
    unique_id = f"{uuid}:{entry.data[CONF_SITE_KEY]}"
    if hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, unique_id):
        return
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_UUID: uuid}, unique_id=unique_id
    )
    # The new gateway is no longer to be set up.
    for flow in hass.config_entries.flow.async_progress_by_handler(
        DOMAIN, match_context={"unique_id": uuid}
    ):
        hass.config_entries.flow.async_abort(flow["flow_id"])

    device_registry = dr.async_get(hass)
    hub_device, new_hub_device = (
        device_registry.async_get_device_by_identifier((DOMAIN, key), entry.entry_id)
        for key in (replaced, uuid)
    )
    if hub_device is not None and new_hub_device is None:
        device_registry.async_update_device(
            hub_device.id, new_identifiers={(DOMAIN, uuid)}
        )

    entity_registry = er.async_get(hass)
    for entity in list(entity_registry.entities.values()):
        if entity.platform != DOMAIN or not entity.unique_id.startswith(
            f"{replaced}::"
        ):
            continue
        new_unique_id = entity.unique_id.replace(replaced, uuid, 1)
        if not entity_registry.async_get_entity_id(
            entity.domain, DOMAIN, new_unique_id
        ):
            entity_registry.async_update_entity(
                entity.entity_id, new_unique_id=new_unique_id
            )


async def _async_first_poll(
    entry: LifedomusConfigEntry, coordinators: tuple[LdCoordinator[Any], ...]
) -> None:
    """Poll every device category, as long as the gateway gives one of them.

    Sequential polls keep the load on the embedded gateway moderate and avoid
    concurrent session refreshes on the shared API client. The devices of a
    failed category are added by its first successful poll.

    Raises:
        ConfigEntryNotReady: If no category could be read, or if one could not
            and will not be polled again, polling being disabled for the entry.
    """
    failures: list[ConfigEntryNotReady] = []
    for coordinator in coordinators:
        try:
            await coordinator.async_config_entry_first_refresh()
        except ConfigEntryNotReady as err:
            failures.append(err)
    if failures and (entry.pref_disable_polling or len(failures) == len(coordinators)):
        raise failures[0]
    for coordinator in coordinators:
        if not coordinator.last_update_success:
            _LOGGER.warning(
                "%s starts without its devices: %s",
                coordinator.name,
                coordinator.last_exception,
            )


async def async_setup_entry(hass: HomeAssistant, entry: LifedomusConfigEntry) -> bool:
    """Set up Lifedomus from a config entry."""
    if (host := host_of(entry.data[CONF_HOST])) != entry.data[CONF_HOST]:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_HOST: host}
        )
    api = LifedomusApi(
        hass,
        host,
        certificate_fingerprint=entry.data.get(CONF_CERTIFICATE_FINGERPRINT),
    )

    # Another device may hold the address of the gateway for a while: setup is
    # retried until the recorded gateway is back or the user accepts the new one.
    try:
        uuid = await _async_identify_gateway(hass, entry, api)
    except LifedomusIdentityError as err:
        async_create_identity_issue(hass, entry, LifedomusIdentityIssue.CERTIFICATE)
        raise ConfigEntryNotReady(**failure_translation(err, host)) from err
    except LifedomusApiError as err:
        raise ConfigEntryNotReady(**failure_translation(err, host)) from err
    async_delete_identity_issue(hass, entry, LifedomusIdentityIssue.CERTIFICATE)

    try:
        version = await api.async_get_version()
    except LifedomusApiError:
        version = None

    api.set_auth_context(
        site_key=entry.data[CONF_SITE_KEY],
        user_key=entry.data[CONF_USER_KEY],
        password=entry.data[CONF_PASSWORD],
    )
    try:
        await api.async_refresh_session()
    except LifedomusAuthError as err:
        raise ConfigEntryAuthFailed(**failure_translation(err, host)) from err
    except LifedomusApiError as err:
        raise ConfigEntryNotReady(**failure_translation(err, host)) from err

    # Register the gateway as the hub device; child devices link to it through via_device_id.
    # Its hardware version is unknown.
    device_registry = dr.async_get(hass)
    hub_device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, uuid)},
        manufacturer=MANUFACTURER,
        model=MODEL,
        name=MODEL,
        hw_version=None,
        configuration_url=f"https://{host}:{LD_PORT}/",
    )
    if version is not None:
        # Otherwise, the hub keeps its last known version.
        device_registry.async_update_device(hub_device.id, sw_version=version)

    runtime = LifedomusRuntimeData(
        api=api,
        uuid=uuid,
        version=version,
        hub_device_id=hub_device.id,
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
        system_variables=LifedomusSystemVariableCoordinator(hass, api, entry),
    )
    await _async_first_poll(entry, runtime.coordinators)
    entry.runtime_data = runtime

    # The push monitor starts before the platforms so that notifications
    # arriving during setup already reach the coordinators.
    await runtime.monitor.async_start()
    entry.async_on_unload(runtime.monitor.async_stop)

    await hass.config_entries.async_forward_entry_setups(entry, _PLATFORMS)
    # Only the variables of the entities added by the platforms are read.
    if any(runtime.system_variables.async_contexts()):
        await runtime.system_variables.async_refresh()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: LifedomusConfigEntry) -> bool:
    """Unload the platforms; the monitor is stopped by its unload callback."""
    return await hass.config_entries.async_unload_platforms(entry, _PLATFORMS)


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: LifedomusConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Allow removing a device that the gateway no longer reports.

    The hub device and devices still present in a coordinator are kept, since
    their entities would be recreated on the next reload. So is every device
    while the gateway does not give one of the categories, which may hold it.
    """
    runtime = entry.runtime_data
    known = {runtime.uuid}.union(
        *(coordinator.data for coordinator in runtime.coordinators)
    )
    return all(
        coordinator.last_update_success for coordinator in runtime.coordinators
    ) and not any(
        domain == DOMAIN and identifier in known
        for domain, identifier in device_entry.identifiers
    )
