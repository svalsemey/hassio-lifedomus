"""Translated causes of the failures of the Lifedomus gateway."""

import logging
from typing import TypedDict

from .api import (
    LifedomusApiError,
    LifedomusAuthError,
    LifedomusIdentityError,
    LifedomusResponseError,
    LifedomusTimeoutError,
)
from .const import DOMAIN, LD_REQUEST_TIMEOUT_S

_LOGGER = logging.getLogger(__name__)


class FailureTranslation(TypedDict):
    """Arguments of a Home Assistant exception telling the cause of a failure."""

    translation_domain: str
    translation_key: str
    translation_placeholders: dict[str, str]


def failure_translation(err: LifedomusApiError, host: str) -> FailureTranslation:
    """Return the translation telling why a request to the gateway failed.

    The keys exist both among the errors of the config flow and the exceptions.
    The message leaves out the details of the error, which the debug log gives.
    """
    _LOGGER.debug("Request to %s failed: %s", host, err)
    placeholders = {"host": host}
    match err:
        case LifedomusAuthError():
            key = "invalid_auth"
        case LifedomusIdentityError():
            key = "identity_changed"
        case LifedomusTimeoutError():
            key = "request_timeout"
            placeholders |= {
                "request": err.request,
                "timeout": f"{LD_REQUEST_TIMEOUT_S:g}",
            }
        case LifedomusResponseError():
            key = "invalid_response"
            placeholders["request"] = err.request
        case _:
            key = "cannot_connect"
    return FailureTranslation(
        translation_domain=DOMAIN,
        translation_key=key,
        translation_placeholders=placeholders,
    )
