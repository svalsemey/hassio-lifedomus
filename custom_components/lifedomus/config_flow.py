"""Lifedomus config flow.

Flows provided by this module:
 - user: pick a discovered gateway (or enter its host), select a site and a
   user, enter the password, then register the 6-digit access code of the
   alarm panel when the site has one.
 - dhcp / integration_discovery: move the entries of a known gateway to the
   host it was discovered at, or offer an unknown gateway for setup and
   continue as the user flow from the site selection.
 - reauth: ask for a new password once the gateway rejects the stored one.
 - reconfigure: change the gateway host, accept the identity of a reset or
   replaced gateway, and keep, replace or clear the stored alarm code.

The certificate of the gateway is recorded when the user selects the gateway
and required by every later request.
"""

from collections.abc import Mapping
import logging
import re
from typing import Any, Final, Self, override

import probatio

from homeassistant.config_entries import (
    SOURCE_REAUTH,
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
)
from homeassistant.const import CONF_HOST, CONF_PASSWORD
from homeassistant.data_entry_flow import AbortFlow, Optional
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
from homeassistant.helpers.typing import DiscoveryInfoType
from homeassistant.util.network import is_ip_address

from .alarm import ALARM_COORDINATOR_CONFIG
from .api import LifedomusApi, LifedomusApiError, LifedomusIdentityError
from .const import (
    CONF_ALARM_CODE,
    CONF_CERTIFICATE_FINGERPRINT,
    CONF_NAME,
    CONF_SITE_KEY,
    CONF_SITE_LABEL,
    CONF_USER_KEY,
    CONF_UUID,
    CONF_VERSION,
    DISCOVERY_TIMEOUT_S,
    DOMAIN,
    MANUAL_SELECT_VALUE,
    MODEL,
)
from .discovery import async_discover_lifedomus
from .failures import failure_translation
from .helpers import host_of
from .repairs import (
    LifedomusIdentityIssue,
    async_create_identity_issue,
    async_get_ssh_host_key,
    identity_placeholders,
    with_identity,
)

_LOGGER = logging.getLogger(__name__)

CLEAR_ALARM_CODE: Final = "clear_alarm_code"
ALARM_CODE_PATTERN: Final = re.compile(r"[0-9]{6}")
# The code disarms the home: it is hidden while typed.
_ALARM_CODE_SELECTOR: Final = TextSelector(
    TextSelectorConfig(type=TextSelectorType.PASSWORD)
)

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
        self._user_name = ""
        self._password = ""
        # Pinned certificate fingerprint, empty until the gateway is selected.
        self._fingerprint = ""
        # Whether the gateway of a reconfiguration is not the recorded one, and
        # the SSH host key then shown, to record with its certificate.
        self._identity_changed = False
        self._ssh_host_key: str | None = None
        self._gateway_choices: list[SelectOptionDict] = []
        # Placeholders of the last request error shown on a form.
        self._error_placeholders: dict[str, str] = {}
        self._sites: dict[str, str] = {}
        self._users: dict[str, str] = {}
        self._alarm_panels: list[str] = []
        # None keeps the stored code during reconfiguration; "" clears it.
        self._alarm_code: str | None = None

    def _new_api(self) -> LifedomusApi:
        """Return an unauthenticated client for the selected host."""
        return LifedomusApi(
            self.hass, self._host, certificate_fingerprint=self._fingerprint or None
        )

    def _error_key(self, err: LifedomusApiError) -> str:
        """Return the error key of a failed request and set its placeholders.

        An entry waiting for a new password is no longer set up nor polled: the
        repair accepting another certificate is offered from here. The other flows
        read the certificate with the address: a reconfiguration asks for it again,
        and the setup of a gateway is aborted, to be started or offered again.
        """
        translation = failure_translation(err, self._host)
        if isinstance(err, LifedomusIdentityError):
            if self.source == SOURCE_RECONFIGURE:
                return "cannot_connect"
            if self.source != SOURCE_REAUTH:
                raise AbortFlow("cannot_connect")
            async_create_identity_issue(
                self.hass, self._get_reauth_entry(), LifedomusIdentityIssue.CERTIFICATE
            )
        self._error_placeholders = translation["translation_placeholders"]
        return translation["translation_key"]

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
        except LifedomusApiError as err:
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
                        label=f"{device.name} ({device.host})",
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
            self._host = host_of(user_input[CONF_HOST])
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

        Any device can announce the UUID of a gateway: an entry, whose password
        is then sent to the host, only follows its recorded certificate.
        """
        self._async_abort_entries_match({CONF_HOST: host})
        self._host = host
        api = self._new_api()
        try:
            fingerprint = await api.async_pin_certificate()
            self._uuid = await api.async_get_uuid()
        except LifedomusApiError:
            return self.async_abort(reason="cannot_connect")

        if entries := [
            entry
            for entry in self._async_current_entries(include_ignore=False)
            if entry.data[CONF_UUID] == self._uuid
        ]:
            for entry in entries:
                if entry.data.get(CONF_CERTIFICATE_FINGERPRINT) != fingerprint:
                    _LOGGER.debug(
                        "Gateway at %s does not present the certificate of %s",
                        host,
                        entry.title,
                    )
                # Entries configured with a hostname rely on name resolution.
                elif is_ip_address(entry.data[CONF_HOST]):
                    self.hass.config_entries.async_update_entry(
                        entry, data={**entry.data, CONF_HOST: host}
                    )
                    if entry.state in (
                        ConfigEntryState.LOADED,
                        ConfigEntryState.SETUP_ERROR,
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
        """Select a site of the gateway; the site identifies the config entry.

        A site restored on another gateway belongs to its existing entry, which
        follows the new gateway once reconfigured.
        """
        if user_input is None:
            return self._show_site_form()
        self._site_key = user_input[CONF_SITE_KEY]
        self._site_label = self._sites[self._site_key]
        self._async_abort_entries_match({CONF_SITE_KEY: self._site_key})
        await self.async_set_unique_id(f"{self._uuid}:{self._site_key}")
        self._abort_if_unique_id_configured()
        return await self.async_step_user_select()

    def _show_site_form(self, errors: dict[str, str] | None = None) -> ConfigFlowResult:
        """Show the sites of the gateway."""
        return self.async_show_form(
            step_id="site_select",
            data_schema=probatio.Schema(
                {probatio.Required(CONF_SITE_KEY): probatio.In(self._sites)}
            ),
            description_placeholders=self._error_placeholders,
            errors=errors,
        )

    async def async_step_user_select(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Select the gateway user, displayed by nickname."""
        if user_input is not None:
            self._user_key = user_input[CONF_USER_KEY]
            self._user_name = self._users[self._user_key]
            return await self.async_step_password()
        try:
            users = await self._new_api().async_get_user_list(self._site_key)
        except LifedomusApiError as err:
            error = self._error_key(err)
            if self.source != SOURCE_USER and error in (
                "cannot_connect",
                "request_timeout",
            ):
                # The gateway may have moved, and its former address ignore the
                # requests. Left open, the flow would prevent the gateway from being
                # offered again at its new address.
                return self.async_abort(reason="cannot_connect")
            return self._show_site_form({"base": error})
        self._users = {user.user_key: user.nickname for user in users}
        if not self._users:
            return self.async_abort(reason="no_user_configured")
        return self.async_show_form(
            step_id="user_select",
            data_schema=probatio.Schema(
                {probatio.Required(CONF_USER_KEY): probatio.In(self._users)}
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
        return self._show_password_form(errors)

    def _show_password_form(self, errors: dict[str, str]) -> ConfigFlowResult:
        """Show the password form, which tells whether a password was already saved."""
        return self.async_show_form(
            step_id="reauth_confirm"
            if self.source in (SOURCE_REAUTH, SOURCE_RECONFIGURE)
            else "password",
            data_schema=STEP_PASSWORD_SCHEMA,
            description_placeholders=self._error_placeholders
            | {"host": self._host, "user": self._user_name or "?"},
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start a reauthentication flow once the gateway rejects the stored password."""
        self._host = entry_data[CONF_HOST]
        self._fingerprint = entry_data.get(CONF_CERTIFICATE_FINGERPRINT, "")
        self._site_key = entry_data[CONF_SITE_KEY]
        self._user_key = entry_data[CONF_USER_KEY]
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the password replacing the stored one, once the gateway rejects it.

        The user is named by the gateway, hence unknown while it does not answer.
        """
        errors: dict[str, str] = {}
        if user_input is not None:
            self._password = user_input[CONF_PASSWORD]
            if (error := await self._async_authenticate()) is None:
                if self.source == SOURCE_RECONFIGURE:
                    return await self.async_step_alarm_code()
                return self.async_update_reload_and_abort(
                    self._get_reauth_entry(),
                    data_updates={CONF_PASSWORD: self._password},
                )
            errors["base"] = error
        if not self._user_name and errors.get("base") in (None, "invalid_auth"):
            try:
                error = await self._async_load_user()
            except AbortFlow:
                # Home Assistant starts this flow: aborted before its first form, it
                # would leave the entry stopped without telling the user.
                if user_input is not None:
                    raise
            else:
                if error is not None:
                    errors.setdefault("base", error)
        return self._show_password_form(errors)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the gateway host, then review the alarm code of the entry.

        The entered host must lead to a gateway holding the site and the user
        of the entry. A gateway other than the recorded one is confirmed before
        it receives the password.
        """
        entry = self._get_reconfigure_entry()
        self._site_key = entry.data[CONF_SITE_KEY]
        self._user_key = entry.data[CONF_USER_KEY]
        self._password = entry.data[CONF_PASSWORD]

        if user_input is None:
            return self._show_reconfigure_form()
        self._host = host_of(user_input[CONF_HOST])
        if (error := await self._async_load_gateway()) is not None or (
            error := await self._async_load_user()
        ) is not None:
            return self._show_reconfigure_form({"base": error})
        replaced = self._uuid != entry.data[CONF_UUID]
        if replaced:
            await self.async_set_unique_id(f"{self._uuid}:{self._site_key}")
            self._abort_if_unique_id_configured(error="site_in_use")
        self._identity_changed = replaced or self._fingerprint != entry.data.get(
            CONF_CERTIFICATE_FINGERPRINT, self._fingerprint
        )
        if not self._identity_changed:
            return await self._async_check_stored_password()
        self._ssh_host_key = await async_get_ssh_host_key(self._host)
        return await self.async_step_identity()

    def _show_reconfigure_form(
        self, errors: dict[str, str] | None = None
    ) -> ConfigFlowResult:
        """Show the host form, filled with the host entered last or the current one."""
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                STEP_HOST_SCHEMA,
                {
                    CONF_HOST: self._host
                    or self._get_reconfigure_entry().data[CONF_HOST]
                },
            ),
            description_placeholders=self._error_placeholders,
            errors=errors,
        )

    async def _async_load_user(self) -> str | None:
        """Read the name of the user of the entry; return an error key on failure.

        The flow is aborted when the gateway does not hold this user and its site.
        """
        try:
            user = await self._new_api().async_get_user(self._site_key, self._user_key)
        except LifedomusApiError as err:
            return self._error_key(err)
        if user is None:
            raise AbortFlow("unique_id_mismatch")
        self._user_name = user.nickname
        return None

    async def async_step_identity(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm the identity of a reset or replaced gateway.

        The identity shown is recorded once the gateway accepts the password.
        """
        if user_input is not None:
            return await self._async_check_stored_password()
        return self.async_show_form(
            step_id="identity",
            description_placeholders={
                "host": self._host,
                **identity_placeholders(self._fingerprint, self._ssh_host_key),
            },
        )

    async def _async_check_stored_password(self) -> ConfigFlowResult:
        """Log in with the password of the entry, then review its alarm code.

        A backup may have restored another password, which is then asked for.
        """
        match await self._async_authenticate():
            case None:
                return await self.async_step_alarm_code()
            case "invalid_auth":
                return await self.async_step_reauth_confirm()
            case error:
                return self._show_reconfigure_form({"base": error})

    async def _async_load_alarm_panels(self) -> str | None:
        """Read the keys of the alarm panels of the site; return an error key on failure."""
        try:
            returns = await self._api.async_request(
                namespace=ALARM_COORDINATOR_CONFIG.list_namespace,
                action=ALARM_COORDINATOR_CONFIG.list_action,
                params={"category_clsid": ALARM_COORDINATOR_CONFIG.category_clsid},
            )
        except LifedomusApiError as err:
            return self._error_key(err)
        self._alarm_panels = [
            device.device_key
            for ret in returns
            for dev_el in ret.findall("device")
            if (
                device := ALARM_COORDINATOR_CONFIG.parse_device(self._api, dev_el)
            ).device_key
            and device.is_panel
        ]
        return None

    async def _async_verify_alarm_code(self, code: str) -> str | None:
        """Check that an alarm panel grants USER access for the code; return an error key otherwise."""
        for device_key in self._alarm_panels:
            try:
                returns = await self._api.async_request(
                    namespace="Mobile",
                    action="GetAlarmeAccessLevel",
                    params={
                        "site_key": self._site_key,
                        "device_key": device_key,
                        "access_code": code,
                    },
                )
            except LifedomusApiError as err:
                return self._error_key(err)
            if any((ret.text or "").strip().upper() == "USER" for ret in returns):
                return None
        return "alarm_code_denied"

    def _show_alarm_code_form(
        self, errors: dict[str, str] | None = None
    ) -> ConfigFlowResult:
        """Show the alarm code form; a stored code can be cleared instead.

        A password refused meanwhile is asked for again.
        """
        if errors == {"base": "invalid_auth"}:
            return self._show_password_form(errors)
        has_code = self.source == SOURCE_RECONFIGURE and bool(
            self._get_reconfigure_entry().data.get(CONF_ALARM_CODE)
        )
        schema: dict[Any, Any] = {
            Optional(
                CONF_ALARM_CODE,
                default="",
                visible={"field": CLEAR_ALARM_CODE, "value": False}
                if has_code
                else None,
            ): _ALARM_CODE_SELECTOR
        }
        if has_code:
            schema[Optional(CLEAR_ALARM_CODE, default=False)] = bool
        return self.async_show_form(
            step_id="alarm_code",
            data_schema=probatio.Schema(schema),
            description_placeholders=self._error_placeholders,
            errors=errors,
        )

    async def async_step_alarm_code(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Register the access code of the alarm panel when the site has one.

        An empty code skips the step, and keeps the stored code unless clearing is
        requested. A non-empty code must be 6 digits and is verified against the
        gateway before being saved. When the gateway does not tell whether the site
        has a panel, the step is shown with the error and a code asks again.
        """
        if user_input is None:
            if (error := await self._async_load_alarm_panels()) is not None:
                return self._show_alarm_code_form({"base": error})
            if not self._alarm_panels:
                return await self._async_finish()
            return self._show_alarm_code_form()

        if user_input.get(CLEAR_ALARM_CODE):
            self._alarm_code = ""
            return await self._async_finish()
        if not (code := user_input[CONF_ALARM_CODE].strip()):
            return await self._async_finish()
        if not ALARM_CODE_PATTERN.fullmatch(code):
            return self._show_alarm_code_form({CONF_ALARM_CODE: "invalid_alarm_code"})
        if not self._alarm_panels:
            if (error := await self._async_load_alarm_panels()) is not None:
                return self._show_alarm_code_form({"base": error})
            if not self._alarm_panels:
                return await self._async_finish()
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
                CONF_PASSWORD: self._password,
                CONF_CERTIFICATE_FINGERPRINT: self._fingerprint,
            }
            if self._identity_changed:
                data = with_identity(data, self._fingerprint, self._ssh_host_key)
            if self._alarm_code is not None:
                data[CONF_ALARM_CODE] = self._alarm_code
            # Setup moves the entry to the UUID of a replaced gateway.
            return self.async_update_reload_and_abort(entry, data=data)

        # The gateway is no longer to be set up.
        for flow in self._async_in_progress(match_context={"unique_id": self._uuid}):
            self.hass.config_entries.flow.async_abort(flow["flow_id"])
        return self.async_create_entry(
            title=self._site_label,
            data={
                CONF_HOST: self._host,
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
