"""Lifedomus config flow.

Flows provided by this module:
 - user: pick a discovered gateway (or enter its host), select a site and a
   user, enter the password, then register the 6-digit access code of the
   alarm panel when the site has one.
 - dhcp / integration_discovery: move the entries of a known gateway to the
   host it was discovered at, or offer an unknown gateway for setup and
   continue as the user flow from the site selection.
 - reauth: ask for a new password once the gateway rejects the stored one.
 - reconfigure: change the gateway host and keep, replace or clear the stored
   alarm code.

The certificate of the gateway is recorded when the user selects the gateway,
on setup and reconfiguration, and required by every later request.
"""

from collections.abc import Mapping
import logging
import re
from typing import Any, Final, Self, override

import probatio

from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
)
from homeassistant.const import CONF_HOST, CONF_PASSWORD
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
)
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
from homeassistant.helpers.typing import DiscoveryInfoType
from homeassistant.util.network import is_ip_address

from .api import (
    LifedomusApi,
    LifedomusApiError,
    LifedomusAuthError,
    LifedomusResponseError,
    LifedomusTimeoutError,
)
from .const import (
    CONF_ALARM_CODE,
    CONF_CERTIFICATE_FINGERPRINT,
    CONF_NAME,
    CONF_SITE_KEY,
    CONF_SITE_LABEL,
    CONF_SSH_HOST_KEY,
    CONF_USER_KEY,
    CONF_UUID,
    CONF_VERSION,
    DISCOVERY_TIMEOUT_S,
    DOMAIN,
    LD_REQUEST_TIMEOUT_S,
    MANUAL_SELECT_VALUE,
    MODEL,
    LdDeviceCategory,
)
from .discovery import async_discover_lifedomus

_LOGGER = logging.getLogger(__name__)

CLEAR_ALARM_CODE: Final = "clear_alarm_code"
ALARM_CODE_PATTERN: Final = re.compile(r"[0-9]{6}")

STEP_HOST_SCHEMA: Final = probatio.Schema(
    {
        probatio.Required(CONF_HOST): probatio.All(
            str, probatio.Strip, probatio.Length(min=1)
        )
    }
)
STEP_PASSWORD_SCHEMA: Final = probatio.Schema({probatio.Required(CONF_PASSWORD): str})


class LifedomusConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the config flow for Lifedomus."""

    VERSION = 1

    # Authenticated client, set once the password is accepted; the alarm code
    # step is only reached afterwards.
    _api: LifedomusApi

    def __init__(self) -> None:
        """Initialize the flow state collected across steps."""
        self._host = ""
        self._uuid = ""
        self._version = ""
        self._site_key = ""
        self._site_label = ""
        self._user_key = ""
        self._password = ""
        # Pinned certificate fingerprint, None until the gateway is selected.
        self._fingerprint: str | None = None
        self._gateway_choices: list[SelectOptionDict] = []
        # Placeholders of the last request error shown on a form.
        self._error_placeholders: dict[str, str] = {}
        self._sites: dict[str, str] = {}
        self._alarm_device_key: str | None = None
        # None keeps the stored code during reconfiguration; "" clears it.
        self._alarm_code: str | None = None

    def _new_api(self) -> LifedomusApi:
        """Return an unauthenticated client for the selected host."""
        return LifedomusApi(
            self.hass, self._host, certificate_fingerprint=self._fingerprint
        )

    def _error_key(self, err: LifedomusApiError) -> str:
        """Return the error key of a failed request and set its placeholders.

        A request left unanswered and an unusable response name the request
        concerned; any other failure means the gateway cannot be reached.
        """
        match err:
            case LifedomusTimeoutError():
                self._error_placeholders = {
                    "request": err.request,
                    "timeout": f"{LD_REQUEST_TIMEOUT_S:g}",
                }
                return "request_timeout"
            case LifedomusResponseError():
                self._error_placeholders = {"request": err.request}
                return "invalid_response"
        return "cannot_connect"

    async def _async_load_gateway(self) -> str | None:
        """Pin the gateway certificate, fetch its version, identity and sites.

        Return an error key on failure. The version comes first, so that the
        debug log tells it even when the identification fails.
        """
        api = self._new_api()
        try:
            self._fingerprint = await api.async_pin_certificate()
            self._version = await api.async_get_version()
            _LOGGER.debug("Gateway %s runs version %s", self._host, self._version)
            self._uuid = await api.async_get_uuid()
            sites = await api.async_get_site_list()
        except LifedomusApiError as err:
            _LOGGER.debug("Gateway %s is not usable: %s", self._host, err)
            return self._error_key(err)
        self._sites = {site.site_key: site.label for site in sites if site.label}
        return None if self._sites else "no_site_configured"

    async def _async_authenticate(self) -> str | None:
        """Log in with the collected credentials; return an error key on failure."""
        api = self._new_api()
        api.set_auth_context(
            site_key=self._site_key, user_key=self._user_key, password=self._password
        )
        try:
            await api.async_refresh_session()
        except LifedomusAuthError as err:
            _LOGGER.debug("Login refused by %s: %s", self._host, err)
            return "invalid_auth"
        except LifedomusApiError as err:
            _LOGGER.debug("Login failed on %s: %s", self._host, err)
            return self._error_key(err)
        self._api = api
        return None

    @override
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Let the user pick a discovered gateway or switch to manual host entry."""
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input[CONF_HOST] == MANUAL_SELECT_VALUE:
                return await self.async_step_gateway_manual()
            self._host = user_input[CONF_HOST]
            if (error := await self._async_load_gateway()) is None:
                return await self.async_step_site_select()
            errors["base"] = error
        else:
            discovered = await async_discover_lifedomus(
                self.hass, timeout=DISCOVERY_TIMEOUT_S
            )
            if not discovered:
                return await self.async_step_gateway_manual()
            self._gateway_choices = [
                SelectOptionDict(value=MANUAL_SELECT_VALUE, label=MANUAL_SELECT_VALUE),
                *(
                    SelectOptionDict(
                        value=device.host,
                        label=f"{device.name} ({device.host}) [{device.uuid}]",
                    )
                    for device in discovered
                ),
            ]
        return self.async_show_form(
            step_id="user",
            data_schema=probatio.Schema(
                {
                    probatio.Required(CONF_HOST): SelectSelector(
                        SelectSelectorConfig(
                            options=self._gateway_choices, translation_key="gateway"
                        )
                    )
                }
            ),
            description_placeholders=self._error_placeholders,
            errors=errors,
        )

    async def async_step_gateway_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the gateway host when discovery found nothing or was skipped."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._host = user_input[CONF_HOST]
            if (error := await self._async_load_gateway()) is None:
                return await self.async_step_site_select()
            errors["base"] = error
        return self.async_show_form(
            step_id="gateway_manual",
            data_schema=STEP_HOST_SCHEMA,
            description_placeholders=self._error_placeholders,
            errors=errors,
        )

    @override
    def is_matching(self, other_flow: Self) -> bool:
        """Return True when another flow targets the same gateway."""
        return other_flow._uuid == self._uuid

    @override
    async def async_step_dhcp(
        self, discovery_info: DhcpServiceInfo
    ) -> ConfigFlowResult:
        """Handle a device carrying the MAC prefix of the gateway hardware."""
        return await self._async_handle_discovery(discovery_info.ip, MODEL)

    @override
    async def async_step_integration_discovery(
        self, discovery_info: DiscoveryInfoType
    ) -> ConfigFlowResult:
        """Handle a gateway found by the background multicast discovery."""
        return await self._async_handle_discovery(
            discovery_info[CONF_HOST], discovery_info[CONF_NAME]
        )

    async def _async_handle_discovery(self, host: str, name: str) -> ConfigFlowResult:
        """Handle a gateway discovered at host.

        Hosts already used by an entry are skipped. Otherwise the gateway is
        identified through its API, like the configured entries, which also
        rejects other devices sharing the MAC prefix of the gateway hardware.
        Entries of a known gateway configured with an IP address are moved to
        the host and reloaded; an unknown gateway is offered for setup.
        """
        self._async_abort_entries_match({CONF_HOST: host})
        self._host = host
        try:
            self._uuid = await self._new_api().async_get_uuid()
        except LifedomusApiError:
            return self.async_abort(reason="cannot_connect")

        if entries := [
            entry
            for entry in self._async_current_entries(include_ignore=False)
            if entry.data[CONF_UUID] == self._uuid
        ]:
            for entry in entries:
                # Entries configured with a hostname rely on name resolution.
                if is_ip_address(entry.data[CONF_HOST]):
                    self.hass.config_entries.async_update_entry(
                        entry, data={**entry.data, CONF_HOST: host}
                    )
                    if entry.state in (
                        ConfigEntryState.LOADED,
                        ConfigEntryState.SETUP_RETRY,
                    ):
                        self.hass.config_entries.async_schedule_reload(entry.entry_id)
            return self.async_abort(reason="already_configured")

        await self.async_set_unique_id(self._uuid)
        self._abort_if_unique_id_configured()
        if self.hass.config_entries.flow.async_has_matching_flow(self):
            return self.async_abort(reason="already_in_progress")
        self.context["title_placeholders"] = {"name": name, "host": host}
        return await self.async_step_discovery_confirm()

    async def async_step_discovery_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm the setup of a discovered gateway, then select a site."""
        errors: dict[str, str] = {}
        if user_input is not None:
            if (error := await self._async_load_gateway()) is None:
                return await self.async_step_site_select()
            errors["base"] = error
        return self.async_show_form(
            step_id="discovery_confirm",
            description_placeholders={
                **self.context["title_placeholders"],
                **self._error_placeholders,
            },
            errors=errors,
        )

    async def async_step_site_select(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Select a site of the gateway; the site identifies the config entry."""
        if user_input is None:
            return self.async_show_form(
                step_id="site_select",
                data_schema=probatio.Schema(
                    {probatio.Required(CONF_SITE_KEY): probatio.In(self._sites)}
                ),
            )
        self._site_key = user_input[CONF_SITE_KEY]
        self._site_label = self._sites[self._site_key]
        await self.async_set_unique_id(f"{self._uuid}:{self._site_key}")
        self._abort_if_unique_id_configured()
        return await self.async_step_user_select()

    async def async_step_user_select(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Select the gateway user, displayed by nickname."""
        if user_input is not None:
            self._user_key = user_input[CONF_USER_KEY]
            return await self.async_step_password()
        try:
            users = await self._new_api().async_get_user_list(self._site_key)
        except LifedomusApiError:
            return self.async_abort(reason="cannot_connect")
        if not (choices := {user.user_key: user.nickname for user in users}):
            return self.async_abort(reason="no_user_configured")
        return self.async_show_form(
            step_id="user_select",
            data_schema=probatio.Schema(
                {probatio.Required(CONF_USER_KEY): probatio.In(choices)}
            ),
        )

    async def async_step_password(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the password of the selected user and validate it."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._password = user_input[CONF_PASSWORD]
            if (error := await self._async_authenticate()) is None:
                return await self.async_step_alarm_code()
            errors["base"] = error
        return self.async_show_form(
            step_id="password",
            data_schema=STEP_PASSWORD_SCHEMA,
            description_placeholders=self._error_placeholders,
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start a reauthentication flow once the gateway rejects the stored password."""
        self._host = entry_data[CONF_HOST]
        self._fingerprint = entry_data.get(CONF_CERTIFICATE_FINGERPRINT)
        self._site_key = entry_data[CONF_SITE_KEY]
        self._user_key = entry_data[CONF_USER_KEY]
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the new password and reload the entry once it is accepted."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._password = user_input[CONF_PASSWORD]
            if (error := await self._async_authenticate()) is None:
                return self.async_update_reload_and_abort(
                    self._get_reauth_entry(),
                    data_updates={CONF_PASSWORD: self._password},
                )
            errors["base"] = error
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=STEP_PASSWORD_SCHEMA,
            description_placeholders={"host": self._host} | self._error_placeholders,
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the gateway host, then review the alarm code of the entry.

        The entered host must lead to the gateway and site of the entry, whose
        certificate is recorded again.
        """
        entry = self._get_reconfigure_entry()
        self._site_key = entry.data[CONF_SITE_KEY]
        self._user_key = entry.data[CONF_USER_KEY]
        self._password = entry.data[CONF_PASSWORD]

        errors: dict[str, str] = {}
        if user_input is not None:
            self._host = user_input[CONF_HOST]
            if (error := await self._async_load_gateway()) is None:
                await self.async_set_unique_id(f"{self._uuid}:{self._site_key}")
                self._abort_if_unique_id_mismatch()
                if (error := await self._async_authenticate()) is None:
                    return await self.async_step_alarm_code()
            errors["base"] = error
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                STEP_HOST_SCHEMA, {CONF_HOST: entry.data[CONF_HOST]}
            ),
            description_placeholders=self._error_placeholders,
            errors=errors,
        )

    async def _async_detect_alarm_device(self) -> str | None:
        """Return the key of the first alarm panel of the site, if any."""
        try:
            returns = await self._api.async_request(
                namespace="Mobile",
                action="GetDevicesFromCatg",
                params={"category_clsid": LdDeviceCategory.SURVEILLANCE_PROTECTION},
            )
        except LifedomusApiError as err:
            _LOGGER.debug("Alarm device detection failed: %s", err)
            return None
        return next(
            (
                self._api.txt("device_key", dev_el)
                for ret in returns
                for dev_el in ret.findall("device")
                if self._api.txt("device_key", dev_el)
            ),
            None,
        )

    async def _async_verify_alarm_code(self, code: str) -> str | None:
        """Check that the gateway grants USER access for the code; return an error key otherwise."""
        try:
            returns = await self._api.async_request(
                namespace="Mobile",
                action="GetAlarmeAccessLevel",
                params={
                    "site_key": self._site_key,
                    "device_key": self._alarm_device_key,
                    "access_code": code,
                },
            )
        except LifedomusApiError:
            return "cannot_connect"
        level = next((ret.text.strip().upper() for ret in returns if ret.text), None)
        return None if level == "USER" else "alarm_code_denied"

    def _show_alarm_code_form(
        self, errors: dict[str, str] | None = None
    ) -> ConfigFlowResult:
        """Show the alarm code form; a clear checkbox is offered when a code is stored."""
        schema: dict[Any, Any] = {probatio.Optional(CONF_ALARM_CODE, default=""): str}
        if self.source == SOURCE_RECONFIGURE and self._get_reconfigure_entry().data.get(
            CONF_ALARM_CODE
        ):
            schema[probatio.Optional(CLEAR_ALARM_CODE, default=False)] = bool
        return self.async_show_form(
            step_id="alarm_code", data_schema=probatio.Schema(schema), errors=errors
        )

    async def async_step_alarm_code(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Register the access code of the alarm panel when the site has one.

        An empty code skips the step on initial setup and keeps the stored code
        during reconfiguration unless clearing is requested. A non-empty code
        must be 6 digits and is verified against the gateway before being saved.
        """
        if user_input is None:
            self._alarm_device_key = await self._async_detect_alarm_device()
            if self._alarm_device_key is None:
                return await self._async_finish()
            return self._show_alarm_code_form()

        if not (code := user_input[CONF_ALARM_CODE].strip()):
            keep_stored = self.source == SOURCE_RECONFIGURE and not user_input.get(
                CLEAR_ALARM_CODE, False
            )
            self._alarm_code = None if keep_stored else ""
            return await self._async_finish()
        if not ALARM_CODE_PATTERN.fullmatch(code):
            return self._show_alarm_code_form({CONF_ALARM_CODE: "invalid_alarm_code"})
        if (error := await self._async_verify_alarm_code(code)) is not None:
            return self._show_alarm_code_form({"base": error})
        self._alarm_code = code
        return await self._async_finish()

    async def _async_finish(self) -> ConfigFlowResult:
        """Create the config entry, or update and reload it during reconfiguration."""
        if self.source == SOURCE_RECONFIGURE:
            entry = self._get_reconfigure_entry()
            data: dict[str, Any] = {
                **entry.data,
                CONF_HOST: self._host,
                CONF_VERSION: self._version,
                CONF_CERTIFICATE_FINGERPRINT: self._fingerprint,
            }
            if self._alarm_code is not None:
                data[CONF_ALARM_CODE] = self._alarm_code
            # Another certificate means a reset or replaced gateway, whose SSH
            # host key is recorded again by the push monitor.
            if self._fingerprint != entry.data.get(CONF_CERTIFICATE_FINGERPRINT):
                data.pop(CONF_SSH_HOST_KEY, None)
            return self.async_update_reload_and_abort(entry, data=data)

        return self.async_create_entry(
            title=self._site_label,
            data={
                CONF_HOST: self._host,
                CONF_NAME: self._site_label,
                CONF_UUID: self._uuid,
                CONF_VERSION: self._version,
                CONF_SITE_KEY: self._site_key,
                CONF_SITE_LABEL: self._site_label,
                CONF_USER_KEY: self._user_key,
                CONF_PASSWORD: self._password,
                CONF_ALARM_CODE: self._alarm_code or "",
                CONF_CERTIFICATE_FINGERPRINT: self._fingerprint,
            },
        )
