"""Fixtures for the Lifedomus tests."""

from collections.abc import AsyncGenerator, Generator
from http import HTTPStatus
import re
from unittest.mock import AsyncMock, patch

from custom_components.lifedomus import _PLATFORMS as _INTEGRATION_PLATFORMS
from custom_components.lifedomus.const import (
    CONF_ALARM_CODE,
    CONF_HOST,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_SITE_KEY,
    CONF_SITE_LABEL,
    CONF_USER_KEY,
    CONF_UUID,
    CONF_VERSION,
    DOMAIN,
    SOAP_NAMESPACE,
    LdDeviceCategory,
)
from defusedxml import ElementTree as ET
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    load_fixture,
    load_json_object_fixture,
)
from pytest_homeassistant.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)
from yarl import URL

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

HOST = "192.168.1.10"
UUID = "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9b0"
VERSION = "5.2.1"
SITE_KEY = "SITE_00000000000000000000000000000000001"
SITE_LABEL = "Home"
USER_KEY = "USER_00000000000000000000000000000000001"
PASSWORD = "secret"
SESSION_KEY = "s3ss10nk3y0000000000000000000000000000ab"
ALARM_DEVICE_KEY = "DEVC_00000000000000000000000000000000900"
ALARM_CODE = "123456"

ENTRY_DATA = {
    CONF_HOST: HOST,
    CONF_NAME: SITE_LABEL,
    CONF_UUID: UUID,
    CONF_VERSION: VERSION,
    CONF_SITE_KEY: SITE_KEY,
    CONF_SITE_LABEL: SITE_LABEL,
    CONF_USER_KEY: USER_KEY,
    CONF_PASSWORD: PASSWORD,
    CONF_ALARM_CODE: ALARM_CODE,
}

type GatewayResponse = str | bytes | HTTPStatus | Exception | list[GatewayResponse]

# Parameters telling apart the requests sent to a shared endpoint.
_DISCRIMINATOR_PATTERN = re.compile(r"<(category_clsid|target_key)>([^<]+)</\1>")

DEVICE_FIXTURES = {
    LdDeviceCategory.ACTUATOR_CLIMATECONTROL: "devices_climate.xml",
    LdDeviceCategory.ACTUATOR_LIGHT: "devices_light.xml",
    LdDeviceCategory.ACTUATOR_MOTOR: "devices_cover.xml",
    LdDeviceCategory.ACTUATOR_REMOTE_CONTROL: "devices_push_button.xml",
    LdDeviceCategory.MEASURE_CONSUMPTION: "devices_energy.xml",
    LdDeviceCategory.MEASURE_SENSOR: "devices_sensor.xml",
    LdDeviceCategory.SURVEILLANCE_DETECTOR: "devices_detector.xml",
    LdDeviceCategory.SURVEILLANCE_PROTECTION: "devices_alarm.xml",
}


def soap_envelope(returns: str) -> str:
    """Wrap <return> elements in the SOAP envelope sent by the gateway."""
    return (
        f'<soap:Envelope xmlns:soap="{SOAP_NAMESPACE}"><soap:Body>'
        f'<ns2:Response xmlns:ns2="http://lifedomus.test/">{returns}</ns2:Response>'
        "</soap:Body></soap:Envelope>"
    )


class FakeGateway:
    """Lifedomus gateway answering the HTTP API from canned responses.

    Responses are keyed by "Namespace/Action", optionally extended with the
    category or target key of the request, and may be restricted to one host
    by prefixing the key with "host/"; the most specific key wins. A response
    is the inner XML of the SOAP body, a raw body as bytes, an HTTP status, an
    exception raised by the HTTP client, or a list of responses served in order
    whose last one is then repeated. Requests without a response get an empty
    SOAP body.
    """

    def __init__(self, aioclient_mock: AiohttpClientMocker) -> None:
        """Register the gateway endpoints on the HTTP client mock."""
        self.responses: dict[str, GatewayResponse] = {
            "Account/GetUUID": f"<return>{UUID}</return>",
            "CoreServices/GetVersion": f"<return>{VERSION}</return>",
            "Site/GetNameList": load_fixture("site_list.xml"),
            "User/GetNameList": load_fixture("user_list.xml"),
            "User/Login": f"<return>{SESSION_KEY}</return>",
            "SecureConnect": HTTPStatus.NOT_FOUND,
        }
        self._mock = aioclient_mock
        endpoint = re.compile(r"^https://[^/]+:8443/")
        aioclient_mock.get(endpoint, side_effect=self._async_respond)
        aioclient_mock.post(endpoint, side_effect=self._async_respond)

    def set(self, key: str, response: GatewayResponse) -> None:
        """Set the response of an endpoint."""
        self.responses[key] = response

    def actions(self) -> list[tuple[str, str, str, str | None]]:
        """Return the target, property, action and descriptor of each executed action."""
        return [
            (
                root.findtext(".//target_key", ""),
                root.findtext(".//prop_clsid", ""),
                root.findtext(".//action_clsid", ""),
                root.findtext(".//descriptor"),
            )
            for root in map(
                ET.fromstring, self.requests("CoreServices/ExecuteOneAction")
            )
        ]

    def load_devices(self) -> None:
        """Answer the device, energy, system variable and alarm detail requests."""
        for category, filename in DEVICE_FIXTURES.items():
            self.set(f"Mobile/GetDevicesFromCatg/{category}", load_fixture(filename))
        for variable, returns in load_json_object_fixture(
            "system_variables.json"
        ).items():
            self.set(f"State/GetNewValue/{variable}", str(returns))
        self.set("Mobile/GetTotalDataValue", load_fixture("total_data.xml"))
        self.set("Mobile/GetAlarmFaultObjectList", load_fixture("alarm_faults.xml"))
        self.set("Mobile/GetAlarmHistoryObjectList", load_fixture("alarm_history.xml"))

    def requests(self, key: str) -> list[str]:
        """Return the SOAP payloads sent to an endpoint."""
        return [
            data or ""
            for _, url, data, _ in self._mock.mock_calls
            if url.path.removeprefix("/DomoBox/") == key
        ]

    async def _async_respond(
        self, method: str, url: URL, data: str | None
    ) -> AiohttpClientMockResponse:
        """Answer a request from the canned responses."""
        key = url.path.removeprefix("/DomoBox/").strip("/")
        keys = [key]
        if (match := _DISCRIMINATOR_PATTERN.search(data or "")) is not None:
            keys.insert(0, f"{key}/{match.group(2)}")
        response = next(
            (
                self.responses[candidate]
                for name in keys
                for candidate in (f"{url.host}/{name}", name)
                if candidate in self.responses
            ),
            "",
        )
        if isinstance(response, list):
            response = response.pop(0) if len(response) > 1 else response[0]
        if isinstance(response, Exception):
            raise response
        if isinstance(response, HTTPStatus):
            return AiohttpClientMockResponse(method, url, status=response)
        if isinstance(response, bytes):
            return AiohttpClientMockResponse(method, url, response=response)
        return AiohttpClientMockResponse(method, url, text=soap_envelope(response))


@pytest.fixture(name="gateway")
def gateway_fixture(aioclient_mock: AiohttpClientMocker) -> FakeGateway:
    """Return the fake gateway answering the HTTP API."""
    return FakeGateway(aioclient_mock)


@pytest.fixture(name="mock_config_entry")
def mock_config_entry_fixture() -> MockConfigEntry:
    """Return the config entry of the test site."""
    return MockConfigEntry(
        domain=DOMAIN,
        title=SITE_LABEL,
        unique_id=f"{UUID}:{SITE_KEY}",
        data=ENTRY_DATA,
    )


@pytest.fixture(name="platforms")
def platforms_fixture() -> list[Platform]:
    """Return the platforms set up by init_integration."""
    return _INTEGRATION_PLATFORMS


@pytest.fixture(name="gateway_overrides")
def gateway_overrides_fixture() -> dict[str, GatewayResponse]:
    """Return the responses replacing the device fixtures in init_integration."""
    return {}


@pytest.fixture
async def init_integration(
    hass: HomeAssistant,
    gateway: FakeGateway,
    gateway_overrides: dict[str, GatewayResponse],
    mock_config_entry: MockConfigEntry,
    platforms: list[Platform],
) -> AsyncGenerator[MockConfigEntry]:
    """Set up the test site with every device and the requested platforms."""
    gateway.load_devices()
    for key, response in gateway_overrides.items():
        gateway.set(key, response)
    mock_config_entry.add_to_hass(hass)
    with patch("custom_components.lifedomus._PLATFORMS", platforms):
        await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()
        yield mock_config_entry


@pytest.fixture
def mock_setup_entry() -> Generator[AsyncMock]:
    """Prevent the config entry from being set up."""
    with patch(
        "custom_components.lifedomus.async_setup_entry", return_value=True
    ) as mock_setup:
        yield mock_setup


@pytest.fixture(autouse=True)
def mock_background_discovery() -> Generator[AsyncMock]:
    """Return the multicast probe run in the background, finding no gateway."""
    with patch(
        "custom_components.lifedomus.async_discover_lifedomus", return_value=[]
    ) as mock_discover:
        yield mock_discover


@pytest.fixture
def mock_discovery() -> Generator[AsyncMock]:
    """Return the multicast probe run by the user step, finding no gateway."""
    with patch(
        "custom_components.lifedomus.config_flow.async_discover_lifedomus",
        return_value=[],
    ) as mock_discover:
        yield mock_discover
