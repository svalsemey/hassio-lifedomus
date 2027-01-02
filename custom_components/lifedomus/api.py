"""Lifedomus API client.

This module provides an asynchronous HTTP client for the Lifedomus gateway.
It exposes minimal helpers to validate connectivity and retrieve basic info
(e.g., version and UUID) and specific helpers to list sites and users.
"""

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from functools import partial
import hashlib
import logging
import math
from typing import Final, TypedDict
from xml.etree.ElementTree import Element
from xml.sax.saxutils import escape

from aiohttp import (
    ClientError,
    ClientSession,
    ClientTimeout,
    Fingerprint,
    ServerFingerprintMismatch,
)
from defusedxml import DefusedXmlException, ElementTree as ET

from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util
from homeassistant.util.ssl import get_default_no_verify_context

from .const import (
    LD_CLSID_SYSTEM_VARIABLES,
    LD_DAY_OF_WEEK_MAPPING,
    LD_HTTP_HEADERS,
    LD_MONTH_MAPPING,
    LD_PORT,
    LD_REQUEST_TIMEOUT_S,
    LD_STATE_VALUE,
    PATTERN_DEVICE_KEY,
    PATTERN_SESSION_KEY,
    PATTERN_SITE_KEY,
    PATTERN_USER_KEY,
    SOAP_NAMESPACE,
    SystemVariableConfig,
)

_LOGGER = logging.getLogger(__name__)

HTTP_RESPONSE_OK: Final = 200
# HTTP statuses the gateway returns when a session key is no longer accepted.
SESSION_RETRY_STATUSES: Final[frozenset[int]] = frozenset({401, 403, 500})
# Errors raised by defusedxml for a text that is not XML, or XML it refuses to
# parse, such as entity declarations.
XML_PARSE_ERRORS: Final = (ET.ParseError, DefusedXmlException)


@dataclass(slots=True)
class SiteInfo:
    """Container for Lifedomus site information."""

    site_key: str
    label: str
    currency: str
    date_format: str
    time_format: str
    order_view: int
    default: bool


@dataclass(slots=True)
class UserInfo:
    """Container for Lifedomus user information."""

    user_key: str
    nickname: str
    order_view: int


class LdTotalDataValue(TypedDict):
    """Totals of an energy meter returned by Mobile/GetTotalDataValue."""

    value: float | None
    value_reset: float | None
    date: str | None
    date_reset: str | None


class LifedomusApiError(Exception):
    """Base exception for Lifedomus API errors."""


class LifedomusAuthError(LifedomusApiError):
    """Authentication refused by the gateway."""


class LifedomusIdentityError(LifedomusApiError):
    """Gateway other than the recorded one, told by its certificate or its UUID."""


class LifedomusRequestError(LifedomusApiError):
    """Failure of a gateway request, named 'Namespace/Action' in request."""

    def __init__(self, message: str, *, request: str) -> None:
        """Initialize the error with the name of the failed request."""
        super().__init__(message)
        self.request = request


class LifedomusTimeoutError(LifedomusRequestError):
    """Request left unanswered by the gateway within the request timeout."""


class LifedomusResponseError(LifedomusRequestError):
    """Response that cannot be used: HTTP error status, invalid XML or missing value."""


type SystemVariableValue = bool | date | datetime | int | float | str | None


def parse_bool(txt: str | None) -> bool | None:
    """Convert a textual boolean to a Python boolean, or None when it is not one."""
    return {"true": True, "false": False}.get((txt or "").strip().lower())


def parse_number(txt: str | None, *, prefer_int: bool = False) -> float | int | None:
    """Convert a string with optional comma decimal separator to a number.

    Exact integers are returned as int when prefer_int is set; invalid or
    missing text yields None, like the NaN and infinite values float() accepts.
    """
    try:
        val = float((txt or "").strip().replace(",", "."))
    except ValueError:
        return None
    if not math.isfinite(val):
        return None
    return int(val) if prefer_int and val.is_integer() else val


def _parse_date(parent: Element | None) -> date | None:
    """Return the date held by the dayInMonth, month name and year children, or None."""
    if (
        parent is None
        or (month := LD_MONTH_MAPPING.get(parent.findtext("month", "").strip().upper()))
        is None
    ):
        return None
    try:
        return date(
            int(parent.findtext("year", "")),
            month,
            int(parent.findtext("dayInMonth", "")),
        )
    except ValueError:
        return None


def _parse_time(
    value: Element | None, config: SystemVariableConfig
) -> datetime | str | None:
    """Return a TIME value of a system variable, or None when it is incomplete.

    Durations are formatted as HH:MM, timestamps are dated today in the time
    zone of the gateway, and other times are formatted as HH:MM±HH:MM.
    """
    if value is None:
        return None
    try:
        hour = int(value.findtext("hour", ""))
        minute = int(value.findtext("minute", ""))
        if config.sensor_class == SensorDeviceClass.DURATION:
            return f"{hour:02d}:{minute:02d}"
        offset = int(value.findtext("GMTOffsetInMinute", ""))
        if issubclass(config.value_type, datetime):
            return dt_util.now(timezone(timedelta(minutes=offset))).replace(
                hour=hour, minute=minute, second=0, microsecond=0
            )
    except ValueError, OverflowError:
        return None
    sign = "+" if offset >= 0 else "-"
    return (
        f"{hour:02d}:{minute:02d}{sign}{abs(offset) // 60:02d}:{abs(offset) % 60:02d}"
    )


def build_action_descriptor(args: dict[str, str | int | float]) -> str:
    """Build the XML descriptor of an ExecuteOneAction call.

    The descriptor is built as:
        <args>
          <arg><name>n1</name><value>v1</value></arg>
          <arg><name>n2</name><value>v2</value></arg>
          ...
        </args>
    """
    return "<args>{}</args>".format(
        "".join(
            f"<arg><name>{escape(name)}</name><value>{escape(str(value))}</value></arg>"
            for name, value in args.items()
        )
    )


class LifedomusApi:
    """Asynchronous client for the Lifedomus API."""

    def __init__(
        self,
        hass: HomeAssistant,
        host: str,
        *,
        certificate_fingerprint: str | None = None,
        request_timeout: float = LD_REQUEST_TIMEOUT_S,
    ) -> None:
        """Initialize the API client.

        The certificate of the gateway is self-signed: instead of being verified
        against an authority, it is pinned by its SHA-256 fingerprint, given in
        hexadecimal or read by async_pin_certificate(). Requests sent before any
        pinning accept every certificate.
        """
        self._hass = hass
        self._host = host.strip().rstrip("/")
        self._timeout = ClientTimeout(total=request_timeout)
        self._session: ClientSession = async_get_clientsession(hass, verify_ssl=False)
        self._ssl: Fingerprint | bool = (
            False
            if certificate_fingerprint is None
            else Fingerprint(bytes.fromhex(certificate_fingerprint))
        )
        # Authentication context used for automatic session refresh.
        self._site_key: str | None = None
        self._user_key: str | None = None
        self._password: str | None = None
        self._session_key: str | None = None
        # Renewals of the session, counted so that the requests refused together
        # share a single one and its error, if any.
        self._renewal_lock = asyncio.Lock()
        self._renewals = 0
        self._renewal_error: LifedomusApiError | None = None

    def _ensure_valid_device_key(self, value: str) -> str:
        """Validate and return a device/target key in the expected format."""
        if not value or not PATTERN_DEVICE_KEY.fullmatch(value):
            # The keys are those of the devices listed by the gateway.
            raise LifedomusResponseError(
                "Invalid device_key/target_key format; expected pattern '^DEVC_[0-9]{35}$'",
                request="Mobile/GetDevicesFromCatg",
            )
        return value

    def txt(self, tag: str, parent: Element) -> str:
        """Return the stripped text content of the given tag from the parent element."""
        el = parent.find(tag)
        return el.text.strip() if el is not None and el.text is not None else ""

    @staticmethod
    def txt_path(parent: Element, path: str) -> str | None:
        """Return stripped text at a relative XPath-like path, or None.

        Args:
            parent: Parent XML element from which the path is evaluated.
            path: Relative path (Element.find syntax) to the desired node.

        Returns:
            The stripped text when present, otherwise None.
        """
        el = parent.find(path)
        return el.text.strip() if el is not None and el.text is not None else None

    async def async_get_uuid(self) -> str:
        """Return UUID."""
        namespace = "Account"
        action = "GetUUID"
        elements = await self.async_request(namespace=namespace, action=action)
        if not elements or not (uuid := (elements[0].text or "").strip()):
            raise LifedomusResponseError(
                f"No UUID found in response from {namespace}/{action} on {self._host}",
                request=f"{namespace}/{action}",
            )
        return uuid

    async def async_get_version(self) -> str:
        """Return version information."""
        namespace = "CoreServices"
        action = "GetVersion"
        elements = await self.async_request(namespace=namespace, action=action)
        if not elements or elements[0].text is None:
            raise LifedomusResponseError(
                f"No version information found in response from {namespace}/{action} on {self._host}",
                request=f"{namespace}/{action}",
            )
        return elements[0].text.strip()

    async def async_get_site_list(self) -> list[SiteInfo]:
        """Return the ordered site list.

        Site key format is validated here when parsing the response.
        """
        returns = await self.async_request(namespace="Site", action="GetNameList")

        sites: list[SiteInfo] = []
        for ret in returns:
            order_raw = self.txt(tag="order_view", parent=ret)
            order_view = int(order_raw) if order_raw.isdigit() else 0

            site_key = self.txt(tag="site_key", parent=ret)
            if not site_key or not PATTERN_SITE_KEY.fullmatch(site_key):
                raise LifedomusResponseError(
                    "Invalid site_key format; expected pattern '^SITE_[0-9]{35}$'",
                    request="Site/GetNameList",
                )
            label = self.txt(tag="label", parent=ret)

            sites.append(
                SiteInfo(
                    site_key=site_key,
                    label=label,
                    currency=self.txt(tag="currency", parent=ret),
                    date_format=self.txt(tag="dateFormat", parent=ret),
                    time_format=self.txt(tag="timeFormat", parent=ret),
                    order_view=order_view,
                    default=bool(self.txt(tag="deft", parent=ret) == "true"),
                )
            )

        sites.sort(key=lambda s: s.order_view)
        return sites

    async def async_get_user_list(self, site_key: str) -> list[UserInfo]:
        """Return the user list for a given site.

        User key format is validated here when parsing the response.
        The provided site_key is trusted at this point.
        """
        returns = await self.async_request(
            namespace="User", action="GetNameList", params={"site_key": site_key}
        )

        users: list[UserInfo] = []

        for ret in returns:
            nickname = self.txt(tag="nickname", parent=ret)
            user_key = self.txt(tag="user_key", parent=ret)
            order_raw = self.txt(tag="order_view", parent=ret)
            order_view = int(order_raw) if order_raw.isdigit() else 0

            # Validate user_key only during parsing of User/GetNameList.
            if not user_key or not PATTERN_USER_KEY.fullmatch(user_key):
                raise LifedomusResponseError(
                    "Invalid user_key format; expected pattern '^USER_[0-9]{35}$'",
                    request="User/GetNameList",
                )

            if nickname:
                users.append(
                    UserInfo(
                        user_key=user_key,
                        nickname=nickname or user_key,
                        order_view=order_view,
                    )
                )

        users.sort(key=lambda u: u.order_view)
        return users

    async def async_get_user(self, site_key: str, user_key: str) -> UserInfo | None:
        """Return a user of a site, None if the gateway does not hold both.

        The lists are given without logging in.
        """
        if all(site.site_key != site_key for site in await self.async_get_site_list()):
            return None
        return next(
            (
                user
                for user in await self.async_get_user_list(site_key)
                if user.user_key == user_key
            ),
            None,
        )

    def set_auth_context(self, *, site_key: str, user_key: str, password: str) -> None:
        """Set the authentication context used for User/Login and session refresh.

        Args:
            site_key: The site key to authenticate against.
            user_key: The user key used for the login.
            password: The password for the user.
        """
        self._site_key = site_key
        self._user_key = user_key
        self._password = password

    def _set_session_key(self, session_key: str) -> None:
        """Validate and store the current session key.

        Args:
            session_key: The raw session key returned by the gateway.

        Raises:
            LifedomusResponseError: If the key does not match the expected format.
        """
        cleaned_key = session_key.strip()
        if not PATTERN_SESSION_KEY.fullmatch(cleaned_key):
            raise LifedomusResponseError(
                "Invalid session_key format; expected '^[a-z0-9]{40}$'",
                request="User/Login",
            )
        self._session_key = cleaned_key

    def _build_payload(
        self, namespace: str, action: str, params: Mapping[str, object] | None
    ) -> tuple[str, str]:
        """Return the HTTP method and SOAP payload of a request.

        Account/GetUUID and CoreServices/GetVersion are plain GET requests; every
        other call is a SOAP POST carrying the parameters and, except for Login
        and GetNameList, the current session key.
        """
        if (namespace, action) in {
            ("Account", "GetUUID"),
            ("CoreServices", "GetVersion"),
        }:
            return "GET", ""

        post_params = dict(params) if params else {}
        if (
            action not in {"Login", "GetNameList"}
            and "session_key" not in post_params
            and self._session_key is not None
        ):
            post_params["session_key"] = self._session_key

        # Device and target keys are validated unless they address a system variable.
        if post_params.get("target_type") != "SYSTEM_VARIABLE":
            for key_name in ("device_key", "target_key"):
                if key_name in post_params:
                    post_params[key_name] = self._ensure_valid_device_key(
                        str(post_params[key_name])
                    )

        domain_hint = (
            "domobox" if namespace in {"CoreServices", "State"} else "domoboxbusiness"
        )
        params_xml = "".join(
            f"<{escape(str(k))}>{escape(str(v))}</{escape(str(k))}>"
            for k, v in post_params.items()
        )
        return "POST", (
            f'<soap:Envelope xmlns:soap="{SOAP_NAMESPACE}">'
            "<soap:Body>"
            f'<ns2:{escape(action)} xmlns:ns2="http://{escape(namespace)}.ws.{escape(domain_hint)}.com/">'
            f"{params_xml}"
            f"</ns2:{escape(action)}>"
            "</soap:Body>"
            "</soap:Envelope>"
        )

    async def async_pin_certificate(self) -> str:
        """Pin the certificate presented by the gateway and return its fingerprint.

        The certificate is read over a TLS connection without verification,
        since it is self-signed; every later request requires the same
        certificate.
        """
        try:
            async with asyncio.timeout(self._timeout.total):
                _, writer = await asyncio.open_connection(
                    self._host, LD_PORT, ssl=get_default_no_verify_context()
                )
        except (OSError, ValueError) as err:
            # An empty host is refused, and one that cannot be a name, such as
            # "192.168.1..20", is not encoded.
            raise LifedomusApiError(
                f"Cannot read the certificate of {self._host}: {err}"
            ) from err
        certificate = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
        writer.close()
        if not certificate:
            raise LifedomusApiError(f"No certificate presented by {self._host}")
        digest = hashlib.sha256(certificate).digest()
        self._ssl = Fingerprint(digest)
        return digest.hex()

    async def _async_http_request(
        self, method: str, path: str, data: str | None = None
    ) -> tuple[int, str]:
        """Send an HTTP request to the gateway, checking the pinned certificate.

        Return the status and the body of the response. The body is only read
        for a successful status, and is empty otherwise. The outcome and
        duration of every request are logged at debug level, without its content.
        """
        request = path.removeprefix("DomoBox/").partition("?")[0]
        loop = asyncio.get_running_loop()
        start = loop.time()
        log_outcome = partial(
            _LOGGER.debug, "%s %s on %s: %s after %.1f s", method, request, self._host
        )
        outcome = "no answer"
        try:
            async with self._session.request(
                method,
                f"https://{self._host}:{LD_PORT}/{path}",
                headers=LD_HTTP_HEADERS,
                data=data,
                timeout=self._timeout,
                ssl=self._ssl,
            ) as resp:
                status = resp.status
                outcome = f"HTTP {status}"
                text = await resp.text() if status == HTTP_RESPONSE_OK else ""
        except ServerFingerprintMismatch as err:
            raise LifedomusIdentityError(
                f"Certificate of {self._host} differs from the pinned one"
            ) from err
        except TimeoutError as err:
            log_outcome(f"{outcome}, timed out", loop.time() - start)
            raise LifedomusTimeoutError(
                f"No answer to {request} from {self._host} "
                f"within {self._timeout.total:g} s",
                request=request,
            ) from err
        except UnicodeDecodeError as err:
            log_outcome(f"{outcome}, undecodable body", loop.time() - start)
            raise LifedomusResponseError(
                f"Undecodable response to {request} from {self._host}: {err}",
                request=request,
            ) from err
        except ClientError as err:
            log_outcome(f"{outcome}, {err!r}", loop.time() - start)
            raise LifedomusApiError(
                f"HTTP error while calling {path} on {self._host}: {err}"
            ) from err
        log_outcome(outcome, loop.time() - start)
        return status, text

    async def async_request_text(
        self,
        namespace: str,
        action: str,
        params: Mapping[str, object] | None = None,
    ) -> str:
        """Perform a gateway request and return the raw response body.

        A status suggesting a rejected session key triggers one renewal of the
        session before the request is retried. Every other failure is a
        LifedomusApiError: authentication outcomes travel in the SOAP body and
        are interpreted by async_refresh_session().
        """
        attempted_refresh = False
        while True:
            renewals = self._renewals
            method, payload = self._build_payload(namespace, action, params)
            status, text = await self._async_http_request(
                method, f"DomoBox/{namespace}/{action}", payload or None
            )

            if (
                status in SESSION_RETRY_STATUSES
                and self._session_key is not None
                and action != "Login"
                and not attempted_refresh
            ):
                await self._async_renew_session(renewals)
                attempted_refresh = True
                continue
            if status != HTTP_RESPONSE_OK:
                raise LifedomusResponseError(
                    f"HTTP {status} returned by {namespace}/{action} on {self._host}",
                    request=f"{namespace}/{action}",
                )
            return text

    async def async_request(
        self,
        namespace: str,
        action: str,
        params: Mapping[str, object] | None = None,
    ) -> list[Element]:
        """Perform a gateway request and return the <return> elements of the SOAP body."""
        return self.parse_returns(
            await self.async_request_text(namespace, action, params),
            f"{namespace}/{action}",
        )

    def parse_returns(self, text: str, source: str) -> list[Element]:
        """Return the <return> elements of the SOAP body of a response from source."""
        try:
            root = ET.fromstring(text)
        except XML_PARSE_ERRORS as err:
            raise LifedomusResponseError(
                f"Invalid XML from {source} on {self._host}: {err}", request=source
            ) from err
        if (body_el := root.find(f"{{{SOAP_NAMESPACE}}}Body")) is None:
            raise LifedomusResponseError(
                f"SOAP Body not found in XML from {source} on {self._host}",
                request=source,
            )
        return body_el.findall(".//return")

    async def async_refresh_session(self) -> None:
        """Open a session through User/Login and store its key.

        The gateway answers a rejected login with HTTP 200 and an empty
        LoginResponse, so the absence of a session key is the authentication
        failure signal.

        Raises:
            LifedomusAuthError: If the authentication context is incomplete or
                the gateway returned no session key.
            LifedomusApiError: On transport errors or a malformed session key.
        """
        if not (self._site_key and self._user_key and self._password):
            raise LifedomusAuthError(
                "Cannot refresh session: authentication context is incomplete"
            )

        returns = await self.async_request(
            namespace="User",
            action="Login",
            params={
                "site_key": self._site_key,
                "user_key": self._user_key,
                "password": self._password,
            },
        )
        if not returns or not returns[0].text:
            raise LifedomusAuthError(
                f"Login refused by {self._host}: no session key returned"
            )
        self._set_session_key(returns[0].text)

    async def _async_renew_session(self, renewals: int) -> None:
        """Renew the session, once for all the requests refused together.

        renewals is the number of renewals when the refused request was built.
        When another request has renewed the session since, or failed to, the
        caller shares its outcome: a refused password is thus submitted once. A
        renewal cancelled with its request has no outcome, and is done again.
        """
        async with self._renewal_lock:
            if renewals == self._renewals:
                self._renewal_error = None
                try:
                    await self.async_refresh_session()
                except LifedomusApiError as err:
                    self._renewal_error = err
                self._renewals += 1
            if self._renewal_error is not None:
                raise self._renewal_error

    async def async_execute_one_action(
        self,
        *,
        target_key: str,
        prop_clsid: str,
        action_clsid: str,
        prop_numr: int = 0,
        descriptor: str | None = None,
    ) -> list[Element]:
        """Execute a CoreServices/ExecuteOneAction call with common defaults.

        This helper centralizes the standard payload used across platforms.
        """
        params: dict[str, object] = {
            "site_key": self._site_key,
            "user_key": self._user_key,
            "target_key": self._ensure_valid_device_key(target_key),
            "prop_clsid": prop_clsid,
            "prop_numr": int(prop_numr),
            "action_clsid": action_clsid,
        }
        if descriptor:
            params["descriptor"] = descriptor

        return await self.async_request(
            namespace="CoreServices", action="ExecuteOneAction", params=params
        )

    async def async_get_monitor_private_key(self) -> str:
        """Return the SSH private key content for 'ld-remote' monitoring.

        The key is fetched using a GET request on /SecureConnect?format=classic.
        The returned content is expected to be a PEM-encoded private key.
        """
        status, key_text = await self._async_http_request(
            "GET", "SecureConnect?format=classic"
        )
        if status != HTTP_RESPONSE_OK:
            raise LifedomusApiError(
                f"Failed to fetch SecureConnect key on {self._host} (status {status})"
            )

        # Basic sanity check for PEM content
        if "BEGIN" not in key_text or "PRIVATE KEY" not in key_text:
            raise LifedomusApiError(
                "Invalid SecureConnect key content returned by gateway"
            )
        return key_text

    async def async_get_total_data_value(
        self, *, site_key: str, device_key: str, value_type: str = "elec"
    ) -> LdTotalDataValue:
        """Fetch the totals of an energy meter from Mobile/GetTotalDataValue.

        Values are consumptions in Wh and dates are ISO formatted; unreadable
        fields are None.
        """
        returns = await self.async_request(
            namespace="Mobile",
            action="GetTotalDataValue",
            params={
                "site_key": site_key,
                "device_key": self._ensure_valid_device_key(device_key),
                "type": value_type,
            },
        )

        if not returns:
            raise LifedomusApiError(
                f"No data returned by GetTotalDataValue for device {device_key}"
            )

        ret = returns[0]
        return LdTotalDataValue(
            value=parse_number(self.txt_path(ret, "value")),
            value_reset=parse_number(self.txt_path(ret, "value_reset")),
            date=None
            if (day := _parse_date(ret.find("date"))) is None
            else day.isoformat(),
            date_reset=(
                None
                if (day_reset := _parse_date(ret.find("date_reset"))) is None
                else day_reset.isoformat()
            ),
        )

    async def async_get_system_variable(
        self, *, site_key: str, variable_key: str
    ) -> SystemVariableValue:
        """Fetch a system variable value from State/GetNewValue.

        Args:
            site_key: Site key for the request.
            variable_key: System variable key (e.g., CLSID-SYSTEM-WEB, CLSID-SYSTEM-TIME).

        Returns:
            The parsed value as int, float, bool, str (ISO 8601 for string TIME, HH:MM for DURATION), datetime (for datetime TIME) or None if unavailable.
        """
        returns = await self.async_request(
            namespace="State",
            action="GetNewValue",
            params={
                "site_key": site_key,
                "target_key": variable_key,
                "target_type": "SYSTEM_VARIABLE",
                "state_clsid": LD_STATE_VALUE,
                "prop_numr": 0,
            },
        )

        if not returns:
            return None

        ret = returns[0]
        config = LD_CLSID_SYSTEM_VARIABLES[variable_key]
        text = self.txt_path(ret, "value")
        match self.txt_path(ret, "type"):
            case "BOOLEAN" if config.value_type is bool:
                return parse_bool(text)
            case "DAY_OF_MONTH" | "NUMERIC" if config.value_type in (int, float):
                return parse_number(text, prefer_int=config.value_type is int)
            case "DAY_OF_WEEK" if config.value_type is str and (text or "").isdigit():
                return LD_DAY_OF_WEEK_MAPPING.get(int(text or ""))
            case "DATE" if issubclass(config.value_type, date):
                return _parse_date(ret.find("value"))
            case "TIME":
                return _parse_time(ret.find("value"), config)
        return None
