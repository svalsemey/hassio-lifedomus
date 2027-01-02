"""Repair issues and flows for Lifedomus.

The identity of a gateway, its TLS certificate and SSH host key, is recorded on
first contact and checked on every connection. A gateway presenting another
identity is refused before anything is sent to it, and a repair issue lets the
user accept the new identity after a reset, an update or a replacement of the
gateway.
"""

import asyncio
from collections.abc import Mapping
from enum import StrEnum
from itertools import batched
import logging
from typing import TYPE_CHECKING, Any

import asyncssh

from homeassistant.components.repairs import RepairsFlow, RepairsFlowResult
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from .api import LifedomusApi, LifedomusApiError
from .const import (
    CONF_CERTIFICATE_FINGERPRINT,
    CONF_HOST,
    CONF_SITE_KEY,
    CONF_SSH_HOST_KEY,
    CONF_USER_KEY,
    DOMAIN,
    LD_MONITOR_SSH_PORT,
    LD_REQUEST_TIMEOUT_S,
)

_LOGGER = logging.getLogger(__name__)


class LifedomusIdentityIssue(StrEnum):
    """Part of the recorded identity the gateway no longer presents.

    The values are the translation keys of the issues. Another certificate stops
    every communication, another SSH host key the push updates only.
    """

    CERTIFICATE = "identity_changed"
    SSH_HOST_KEY = "ssh_host_key_changed"


@callback
def async_create_identity_issue(
    hass: HomeAssistant, entry: ConfigEntry, issue: LifedomusIdentityIssue
) -> None:
    """Report that the gateway of an entry presents another identity."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"{issue}_{entry.entry_id}",
        config_entry_id=entry.entry_id,
        data={"entry_id": entry.entry_id, "issue": issue},
        is_fixable=True,
        is_persistent=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key=issue,
        translation_placeholders={"name": entry.title},
    )


@callback
def async_delete_identity_issue(
    hass: HomeAssistant, entry: ConfigEntry, issue: LifedomusIdentityIssue
) -> None:
    """Remove an identity issue of an entry, if any."""
    ir.async_delete_issue(hass, DOMAIN, f"{issue}_{entry.entry_id}")


async def async_get_ssh_host_key(host: str) -> str | None:
    """Return the SSH host key of the gateway in OpenSSH format, None if unreachable."""
    try:
        async with asyncio.timeout(LD_REQUEST_TIMEOUT_S):
            key = await asyncssh.get_server_host_key(host, LD_MONITOR_SSH_PORT)
    except (asyncssh.Error, OSError) as err:
        _LOGGER.debug("Cannot read the SSH host key of %s: %r", host, err)
        return None
    return None if key is None else key.export_public_key().decode().strip()


def identity_placeholders(fingerprint: str, ssh_host_key: str | None) -> dict[str, str]:
    """Return the placeholders showing an identity, with a dash for an unread SSH key."""
    return {
        "certificate": ":".join(
            "".join(byte) for byte in batched(fingerprint.upper(), 2, strict=True)
        ),
        "ssh_host_key": (
            asyncssh.import_public_key(ssh_host_key).get_fingerprint()
            if ssh_host_key
            else "—"
        ),
    }


def with_identity(
    data: Mapping[str, Any], fingerprint: str, ssh_host_key: str | None
) -> dict[str, Any]:
    """Return the data of an entry recording an identity.

    Without SSH host key, none is recorded: the push monitor records the one
    presented on its next connection.
    """
    recorded = {**data, CONF_CERTIFICATE_FINGERPRINT: fingerprint}
    recorded.pop(CONF_SSH_HOST_KEY, None)
    if ssh_host_key is not None:
        recorded[CONF_SSH_HOST_KEY] = ssh_host_key
    return recorded


class IdentityChangedRepairFlow(RepairsFlow):
    """Accept the identity presented by a reset, updated or replaced gateway.

    The identity read when the flow starts is shown to the user, and exactly
    that identity is recorded once confirmed.
    """

    def __init__(self, entry: ConfigEntry, issue: LifedomusIdentityIssue) -> None:
        """Initialize the flow for an identity issue of the entry of the gateway."""
        self._entry = entry
        self._issue = issue
        # Data of the entry compared with the identity shown.
        self._data = entry.data
        self._fingerprint = ""
        self._ssh_host_key: str | None = None

    async def async_step_init(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Read the identity presented by the gateway, then ask for confirmation.

        The entry is only reloaded when the recorded identity is back.
        """
        self._data = self._entry.data
        if self._issue is LifedomusIdentityIssue.CERTIFICATE:
            error = await self._async_read_certificate()
            recorded = self._fingerprint == self._data.get(CONF_CERTIFICATE_FINGERPRINT)
            self._ssh_host_key = await async_get_ssh_host_key(self._data[CONF_HOST])
        else:
            # The recorded certificate is kept, even if another one is presented.
            self._fingerprint = self._data[CONF_CERTIFICATE_FINGERPRINT]
            self._ssh_host_key = await async_get_ssh_host_key(self._data[CONF_HOST])
            error = None if self._ssh_host_key else "cannot_connect"
            recorded = self._ssh_host_key == self._data.get(CONF_SSH_HOST_KEY)
        if error is not None:
            return self.async_abort(reason=error)
        if recorded:
            return self._reload_entry()
        return await self.async_step_confirm()

    async def _async_read_certificate(self) -> str | None:
        """Read the certificate of the gateway; return the reason not to accept it.

        A reset or replaced gateway only holds the site and the user of the
        entry once its backup is restored.
        """
        api = LifedomusApi(self.hass, self._data[CONF_HOST])
        try:
            self._fingerprint = await api.async_pin_certificate()
            user = await api.async_get_user(
                self._data[CONF_SITE_KEY], self._data[CONF_USER_KEY]
            )
        except LifedomusApiError as err:
            _LOGGER.debug("Cannot read the identity of the gateway: %s", err)
            return "cannot_connect"
        return "other_installation" if user is None else None

    def _reload_entry(self) -> RepairsFlowResult:
        """Reload the entry and close the issue."""
        self.hass.config_entries.async_schedule_reload(self._entry.entry_id)
        return self.async_create_entry(data={})

    async def async_step_confirm(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Record the identity once confirmed and reload the entry."""
        if user_input is None:
            return self.async_show_form(
                step_id="confirm",
                description_placeholders={
                    "host": self._data[CONF_HOST],
                    **identity_placeholders(self._fingerprint, self._ssh_host_key),
                },
            )
        if (
            self._entry.data != self._data
            or ir.async_get(self.hass).async_get_issue(DOMAIN, self.issue_id) is None
        ):
            # The entry changed, or its gateway is back, since the identity was
            # read: read it again rather than record an outdated one.
            return await self.async_step_init()
        self.hass.config_entries.async_update_entry(
            self._entry,
            data=with_identity(self._data, self._fingerprint, self._ssh_host_key),
        )
        return self._reload_entry()


async def async_create_fix_flow(
    hass: HomeAssistant,
    issue_id: str,
    data: dict[str, str | int | float | None] | None,
) -> RepairsFlow:
    """Create the flow accepting the new identity of the gateway of an entry."""
    if TYPE_CHECKING:
        assert data is not None
    return IdentityChangedRepairFlow(
        hass.config_entries.async_get_known_entry(str(data["entry_id"])),
        LifedomusIdentityIssue(str(data["issue"])),
    )
