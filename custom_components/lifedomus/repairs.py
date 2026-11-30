"""Repair issues and flows for Lifedomus.

The identity of a gateway, its TLS certificate and SSH host key, is recorded on
first contact and checked on every connection. When the gateway presents
another identity, communication stops and a repair issue lets the user accept
the new identity after a reset, a firmware update or a replacement of the
gateway.
"""

import logging

import asyncssh

from homeassistant.components.repairs import RepairsFlow, RepairsFlowResult
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from .api import LifedomusApi, LifedomusApiError
from .const import (
    CONF_CERTIFICATE_FINGERPRINT,
    CONF_HOST,
    CONF_SSH_HOST_KEY,
    DOMAIN,
    LD_MONITOR_SSH_PORT,
)

_LOGGER = logging.getLogger(__name__)


def _identity_issue_id(entry: ConfigEntry) -> str:
    """Return the identifier of the identity issue of an entry."""
    return f"identity_changed_{entry.entry_id}"


@callback
def async_create_identity_issue(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Report that the gateway of an entry presents another identity."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        _identity_issue_id(entry),
        data={"entry_id": entry.entry_id},
        is_fixable=True,
        is_persistent=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key="identity_changed",
        translation_placeholders={"name": entry.title},
    )


@callback
def async_delete_identity_issue(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove the identity issue of an entry, if any."""
    ir.async_delete_issue(hass, DOMAIN, _identity_issue_id(entry))


async def async_get_ssh_host_key(host: str) -> str | None:
    """Return the SSH host key of the gateway in OpenSSH format, None if unreachable."""
    try:
        key = await asyncssh.get_server_host_key(host, LD_MONITOR_SSH_PORT)
    except (asyncssh.Error, OSError) as err:
        _LOGGER.debug("Cannot read the SSH host key of %s: %s", host, err)
        return None
    return None if key is None else key.export_public_key().decode().strip()


class IdentityChangedRepairFlow(RepairsFlow):
    """Accept the identity presented by a reset, updated or replaced gateway.

    The identity read when the flow starts is shown to the user, and exactly
    that identity is recorded once confirmed.
    """

    def __init__(self, entry: ConfigEntry) -> None:
        """Initialize the flow for the entry of the gateway."""
        self._entry = entry
        self._identity: dict[str, str] = {}

    async def async_step_init(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Read the identity presented by the gateway, then ask for confirmation."""
        host = self._entry.data[CONF_HOST]
        try:
            self._identity[CONF_CERTIFICATE_FINGERPRINT] = await LifedomusApi(
                self.hass, host
            ).async_pin_certificate()
        except LifedomusApiError as err:
            _LOGGER.debug("Cannot read the identity of %s: %s", host, err)
            return self.async_abort(reason="cannot_connect")
        if ssh_host_key := await async_get_ssh_host_key(host):
            self._identity[CONF_SSH_HOST_KEY] = ssh_host_key
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Record the identity once confirmed and reload the entry.

        Without a readable SSH host key, the recorded one is dropped and the
        push monitor records the key presented on its next connection.
        """
        if user_input is not None:
            self.hass.config_entries.async_update_entry(
                self._entry,
                data={
                    key: value
                    for key, value in self._entry.data.items()
                    if key != CONF_SSH_HOST_KEY
                }
                | self._identity,
            )
            self.hass.config_entries.async_schedule_reload(self._entry.entry_id)
            return self.async_create_entry(data={})
        fingerprint = self._identity[CONF_CERTIFICATE_FINGERPRINT].upper()
        return self.async_show_form(
            step_id="confirm",
            description_placeholders={
                "host": self._entry.data[CONF_HOST],
                "certificate": ":".join(
                    fingerprint[i : i + 2] for i in range(0, len(fingerprint), 2)
                ),
                "ssh_host_key": (
                    asyncssh.import_public_key(ssh_host_key).get_fingerprint()
                    if (ssh_host_key := self._identity.get(CONF_SSH_HOST_KEY))
                    else "—"
                ),
            },
        )


async def async_create_fix_flow(
    hass: HomeAssistant,
    issue_id: str,
    data: dict[str, str | int | float | None] | None,
) -> RepairsFlow:
    """Create the flow accepting the new identity of the gateway of an entry."""
    assert data is not None
    return IdentityChangedRepairFlow(
        hass.config_entries.async_get_known_entry(str(data["entry_id"]))
    )
