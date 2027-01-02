"""Fixtures for the Lifedomus tests."""

import asyncio
from collections.abc import AsyncGenerator, Generator
from dataclasses import dataclass
import hashlib
from http import HTTPStatus
import re
from ssl import SSLContext
from typing import Any, Literal, override
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import Fingerprint, ServerFingerprintMismatch
from custom_components.lifedomus import _PLATFORMS as _INTEGRATION_PLATFORMS
from custom_components.lifedomus.const import (
    CONF_ALARM_CODE,
    CONF_CERTIFICATE_FINGERPRINT,
    CONF_HOST,
    CONF_PASSWORD,
    CONF_SITE_KEY,
    CONF_SITE_LABEL,
    CONF_USER_KEY,
    CONF_UUID,
    CONF_VERSION,
    DOMAIN,
    LD_PORT,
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
from homeassistant.data_entry_flow import FlowResult, FlowResultType

HOST = "192.168.1.10"
OTHER_HOST = "192.168.1.20"
UUID = "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9b0"
VERSION = "5.2.1"
SITE_KEY = "SITE_00000000000000000000000000000000001"
SITE_LABEL = "Home"
OTHER_SITE_KEY = "SITE_00000000000000000000000000000000002"
USER_KEY = "USER_00000000000000000000000000000000001"
USER_NAME = "Alice"
# User list of a gateway that does not hold the user of the entry.
OTHER_USER = (
    "<return><user_key>USER_00000000000000000000000000000000002</user_key>"
    "<nickname>Bob</nickname></return>"
)
PASSWORD = "secret"
SESSION_KEY = "s3ss10nk3y0000000000000000000000000000ab"
ALARM_DEVICE_KEY = "DEVC_00000000000000000000000000000000900"
ALARM_CODE = "123456"
CERTIFICATE = b"gateway certificate"
CERTIFICATE_FINGERPRINT = hashlib.sha256(CERTIFICATE).hexdigest()

# Identity of a gateway replacing the one of the entry.
NEW_UUID = "f0e9d8c7b6a5f4e3d2c1b0a9f8e7d6c5b4a3f2e1"
NEW_CERTIFICATE = b"new gateway certificate"
NEW_CERTIFICATE_FINGERPRINT = hashlib.sha256(NEW_CERTIFICATE).hexdigest()

ENTRY_DATA = {
    CONF_HOST: HOST,
    CONF_UUID: UUID,
    CONF_VERSION: VERSION,
    CONF_SITE_KEY: SITE_KEY,
    CONF_SITE_LABEL: SITE_LABEL,
    CONF_USER_KEY: USER_KEY,
    CONF_PASSWORD: PASSWORD,
    CONF_ALARM_CODE: ALARM_CODE,
    CONF_CERTIFICATE_FINGERPRINT: CERTIFICATE_FINGERPRINT,
}
# Entry whose gateway has not been reached since certificates are recorded.
LEGACY_ENTRY_DATA = {
    key: value
    for key, value in ENTRY_DATA.items()
    if key != CONF_CERTIFICATE_FINGERPRINT
}

ALARM_DEVICES = f"Mobile/GetDevicesFromCatg/{LdDeviceCategory.SURVEILLANCE_PROTECTION}"
ACCESS_LEVEL = "Mobile/GetAlarmeAccessLevel"


@dataclass(frozen=True, slots=True)
class BrokenBody:
    """Response whose body fails to be read with an error."""

    error: Exception
    status: HTTPStatus = HTTPStatus.OK


type GatewayResponse = (
    str | bytes | HTTPStatus | BrokenBody | Exception | list[GatewayResponse]
)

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
    # Category not supported by the integration, reported by the diagnostics.
    LdDeviceCategory.ACTUATOR_VENTILATION: "devices_ventilation.xml",
}


class Gate(asyncio.Event):
    """Event holding back the responses of an endpoint until it is set."""

    def __init__(self) -> None:
        """Initialize a closed gate."""
        super().__init__()
        # Set once a request waits at the gate.
        self.reached = asyncio.Event()

    @override
    async def wait(self) -> Literal[True]:
        """Wait for the gate to open."""
        self.reached.set()
        return await super().wait()


def soap_envelope(returns: str) -> str:
    """Wrap <return> elements in the SOAP envelope sent by the gateway."""
    return (
        f'<soap:Envelope xmlns:soap="{SOAP_NAMESPACE}"><soap:Body>'
        f'<ns2:Response xmlns:ns2="http://lifedomus.test/">{returns}</ns2:Response>'
        "</soap:Body></soap:Envelope>"
    )


class BrokenResponse(AiohttpClientMockResponse):
    """HTTP response interrupted after its headers."""

    def __init__(self, method: str, url: URL, body: BrokenBody) -> None:
        """Initialize a response failing with the error of its body."""
        super().__init__(method, url, status=body.status)
        self._error = body.error

    @override
    async def text(self, encoding: str | None = None, errors: str = "strict") -> str:
        """Fail to read the body."""
        raise self._error


class FakeTLS:
    """TLS endpoint of the gateway, presenting its certificate."""

    def __init__(self) -> None:
        """Initialize the endpoint with the certificate of the test gateway."""
        self.certificate = CERTIFICATE
        self.error: Exception | None = None
        self.connections: list[tuple[str, int]] = []

    async def open_connection(
        self, host: str, port: int, *, ssl: SSLContext
    ) -> tuple[None, MagicMock]:
        """Open a connection and return a writer exposing the certificate."""
        if self.error is not None:
            raise self.error
        self.connections.append((host, port))
        writer = MagicMock()
        writer.get_extra_info.return_value.getpeercert.return_value = self.certificate
        return None, writer


class FakeGateway:
    """Lifedomus gateway answering the HTTP API from canned responses.

    Responses are keyed by "Namespace/Action", optionally extended with the
    category or target key of the request, and may be restricted to one host
    by prefixing the key with "host/"; the most specific key wins. A response
    is the inner XML of the SOAP body, a raw body as bytes, an HTTP status, a
    body that cannot be read, an exception raised by the HTTP client, or a list
    of responses served in order whose last one is then repeated. Requests
    without a response get an empty SOAP body.

    Like aiohttp, requests pinning a certificate fail when the TLS endpoint
    presents another one.
    """

    def __init__(self, aioclient_mock: AiohttpClientMocker, tls: FakeTLS) -> None:
        """Register the gateway endpoints on the HTTP client mock."""
        self.responses: dict[str, GatewayResponse] = {
            "Account/GetUUID": f"<return>{UUID}</return>",
            "CoreServices/GetVersion": f"<return>{VERSION}</return>",
            "Site/GetNameList": load_fixture("site_list.xml"),
            "User/GetNameList": load_fixture("user_list.xml"),
            "User/Login": f"<return>{SESSION_KEY}</return>",
            "SecureConnect": HTTPStatus.NOT_FOUND,
        }
        self.gates: dict[str, asyncio.Event] = {}
        self._mock = aioclient_mock
        endpoint = re.compile(r"^https://[^/]+:8443/")
        aioclient_mock.get(endpoint, side_effect=self._async_respond)
        aioclient_mock.post(endpoint, side_effect=self._async_respond)
        match_request = aioclient_mock.match_request

        async def check_certificate(
            method: str, url: str, *, ssl: Fingerprint | bool = True, **kwargs: Any
        ) -> AiohttpClientMockResponse:
            """Reject a pinned certificate other than the presented one."""
            presented = hashlib.sha256(tls.certificate).digest()
            if isinstance(ssl, Fingerprint) and ssl.fingerprint != presented:
                raise ServerFingerprintMismatch(
                    ssl.fingerprint, presented, URL(url).host or "", LD_PORT
                )
            return await match_request(method, url, **kwargs)

        aioclient_mock.match_request = check_certificate

    def set(self, key: str, response: GatewayResponse) -> None:
        """Set the response of an endpoint."""
        self.responses[key] = response

    def hold(self, key: str) -> Gate:
        """Hold back the responses of an endpoint until the returned gate is set."""
        gate = self.gates[key] = Gate()
        return gate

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
        for name in keys:
            if (gate := self.gates.get(name)) is not None:
                await gate.wait()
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
        if isinstance(response, BrokenBody):
            return BrokenResponse(method, url, response)
        if isinstance(response, HTTPStatus):
            return AiohttpClientMockResponse(method, url, status=response)
        if isinstance(response, bytes):
            return AiohttpClientMockResponse(method, url, response=response)
        return AiohttpClientMockResponse(method, url, text=soap_envelope(response))


@pytest.fixture(name="tls", autouse=True)
def tls_fixture() -> Generator[FakeTLS]:
    """Simulate the TLS endpoint read to pin the certificate of the gateway."""
    fake = FakeTLS()
    with patch(
        "custom_components.lifedomus.api.asyncio.open_connection", fake.open_connection
    ):
        yield fake


@pytest.fixture(name="gateway")
def gateway_fixture(aioclient_mock: AiohttpClientMocker, tls: FakeTLS) -> FakeGateway:
    """Return the fake gateway answering the HTTP API."""
    return FakeGateway(aioclient_mock, tls)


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


async def async_complete_credentials(
    hass: HomeAssistant, result: FlowResult
) -> FlowResult:
    """Select the site and the user, then submit the password."""
    assert result["step_id"] == "site_select"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SITE_KEY: SITE_KEY}
    )
    assert result["step_id"] == "user_select"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USER_KEY: USER_KEY}
    )
    assert result["step_id"] == "password"
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: PASSWORD}
    )


def assert_entry_created(result: FlowResult, alarm_code: str = "") -> None:
    """Check the config entry created for the test site."""
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == SITE_LABEL
    assert result["data"] == ENTRY_DATA | {CONF_ALARM_CODE: alarm_code}
    assert result["result"].unique_id == f"{UUID}:{SITE_KEY}"
