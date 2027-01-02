"""Tests for the Lifedomus diagnostics."""

from datetime import timedelta
from http import HTTPStatus
import json

from custom_components.lifedomus.const import (
    DOMAIN,
    LD_POLL_INTERVAL_S,
    LdDeviceCategory,
)
from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant.components.diagnostics import (
    get_diagnostics_for_config_entry,
    get_diagnostics_for_device,
)
from pytest_homeassistant.typing import ClientSessionGenerator
from syrupy.assertion import SnapshotAssertion
from syrupy.filters import props

from homeassistant.components.diagnostics import REDACTED
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

from .conftest import ALARM_CODE, HOST, PASSWORD, SITE_KEY, USER_KEY, UUID, FakeGateway

LIGHT_KEY = "DEVC_00000000000000000000000000000000401"


async def test_entry_diagnostics(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    init_integration: MockConfigEntry,
    snapshot: SnapshotAssertion,
) -> None:
    """Test the config entry diagnostics."""
    diagnostics = await get_diagnostics_for_config_entry(
        hass, hass_client, init_integration
    )

    assert diagnostics == snapshot(exclude=props("raw_devices_by_category"))
    raw = diagnostics["raw_devices_by_category"]
    assert set(raw) == {category.name for category in LdDeviceCategory}
    assert LIGHT_KEY in raw["ACTUATOR_LIGHT"]


async def test_raw_responses_redacted(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    gateway: FakeGateway,
    init_integration: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test that echoed identifiers are blanked, except the site key, and failed requests reported."""
    gateway.set(
        f"Mobile/GetDevicesFromCatg/{LdDeviceCategory.ACTUATOR_LIGHT}",
        HTTPStatus.SERVICE_UNAVAILABLE,
    )
    freezer.tick(timedelta(seconds=LD_POLL_INTERVAL_S))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    gateway.set(
        f"Mobile/GetDevicesFromCatg/{LdDeviceCategory.AUTOMATION_SCENES}",
        f"<return><site_key>{SITE_KEY}</site_key><user_key>{USER_KEY}</user_key>"
        f"<host>{HOST}</host><uuid>{UUID}</uuid><value>{ALARM_CODE}0</value></return>",
    )
    gateway.set(
        f"Mobile/GetDevicesFromCatg/{LdDeviceCategory.AUTOMATION_IO}",
        HTTPStatus.SERVICE_UNAVAILABLE,
    )

    diagnostics = await get_diagnostics_for_config_entry(
        hass, hass_client, init_integration
    )

    dump = json.dumps(diagnostics)
    assert not any(secret in dump for secret in (USER_KEY, HOST, UUID, PASSWORD))
    raw = diagnostics["raw_devices_by_category"]
    assert raw["AUTOMATION_SCENES"].count(REDACTED) == 3
    assert f"<site_key>{SITE_KEY}</site_key>" in raw["AUTOMATION_SCENES"]
    assert diagnostics["entry"]["site_key"] == SITE_KEY
    # Digits unrelated to a secret stay readable, even when they contain one.
    assert f"<value>{ALARM_CODE}0</value>" in raw["AUTOMATION_SCENES"]
    assert raw["AUTOMATION_IO"].startswith("ERROR: HTTP 503")
    assert REDACTED in raw["AUTOMATION_IO"]
    lights = diagnostics["coordinators"]["Lifedomus light coordinator"]
    assert not lights["last_update_success"]
    assert lights["last_exception"] == (
        f"HTTP 503 returned by Mobile/GetDevicesFromCatg on {REDACTED}"
    )


async def test_device_diagnostics(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    gateway: FakeGateway,
    init_integration: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
    snapshot: SnapshotAssertion,
) -> None:
    """Test the diagnostics of a device and of the hub device."""
    gateway.set(
        "Mobile/GetDeviceState",
        f"<return><device><device_key>{LIGHT_KEY}</device_key></device></return>",
    )
    light = device_registry.async_get_device_by_identifier(
        (DOMAIN, LIGHT_KEY), init_integration.entry_id
    )
    hub = device_registry.async_get_device_by_identifier(
        (DOMAIN, UUID), init_integration.entry_id
    )
    assert light is not None
    assert hub is not None

    assert (
        await get_diagnostics_for_device(hass, hass_client, init_integration, light)
        == snapshot
    )
    assert await get_diagnostics_for_device(
        hass, hass_client, init_integration, hub
    ) == await get_diagnostics_for_config_entry(hass, hass_client, init_integration)


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_location_redacted(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    init_integration: MockConfigEntry,
) -> None:
    """Test that the sun variables, which locate the home, are redacted."""
    diagnostics = await get_diagnostics_for_config_entry(
        hass, hass_client, init_integration
    )

    values = diagnostics["system_variables"]["values"]
    assert {key for key, value in values.items() if value == REDACTED} == {
        "CLSID-SYSTEM-SOLAR-AZIMUTH",
        "CLSID-SYSTEM-SOLAR-ELEVATION",
        "CLSID-SYSTEM-TIME-SOLARNOON",
        "CLSID-SYSTEM-TIME-SUNLIGHT",
        "CLSID-SYSTEM-TIME-SUNRISE",
        "CLSID-SYSTEM-TIME-SUNSET",
    }
    assert values["CLSID-SYSTEM-YEAR"] == 2026
