"""Fixtures for the Lifedomus tests."""

from collections.abc import Generator
from http import HTTPStatus
import re
from unittest.mock import AsyncMock, patch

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
)
import pytest
from pytest_homeassistant.common import MockConfigEntry, load_fixture
from pytest_homeassistant.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)
from yarl import URL

HOST = "192.168.1.10"
UUID = "0ye1v0tdf7wh2giezi43a4arf6zzvpyaqbgelhag"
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
    CONF_ALARM_CODE: "",
}

type GatewayResponse = str | HTTPStatus | Exception

_CATEGORY_PATTERN = re.compile(r"<category_clsid>([^<]+)</category_clsid>")


def soap_envelope(returns: str) -> str:
    """Wrap <return> elements in the SOAP envelope sent by the gateway."""
    return (
        f'<soap:Envelope xmlns:soap="{SOAP_NAMESPACE}"><soap:Body>'
        f'<ns2:Response xmlns:ns2="http://lifedomus.test/">{returns}</ns2:Response>'
        "</soap:Body></soap:Envelope>"
    )


class FakeGateway:
    """Lifedomus gateway answering the HTTP API from canned responses.

    Responses are keyed by "Namespace/Action", extended with the category for
    Mobile/GetDevicesFromCatg, and may be restricted to one host by prefixing
    the key with "host/". A response is the inner XML of the SOAP body, an
    HTTP status, or an exception raised by the HTTP client. Requests without a
    response get an empty SOAP body.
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
        if (category := _CATEGORY_PATTERN.search(data or "")) is not None:
            key = f"{key}/{category.group(1)}"
        response = self.responses.get(f"{url.host}/{key}", self.responses.get(key, ""))
        if isinstance(response, Exception):
            raise response
        if isinstance(response, HTTPStatus):
            return AiohttpClientMockResponse(method, url, status=response)
        return AiohttpClientMockResponse(method, url, text=soap_envelope(response))


@pytest.fixture
def gateway(aioclient_mock: AiohttpClientMocker) -> FakeGateway:
    """Return the fake gateway answering the HTTP API."""
    return FakeGateway(aioclient_mock)


@pytest.fixture
def mock_config_entry() -> MockConfigEntry:
    """Return the config entry of the test site."""
    return MockConfigEntry(
        domain=DOMAIN,
        title=SITE_LABEL,
        unique_id=f"{UUID}:{SITE_KEY}",
        data=ENTRY_DATA,
    )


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
