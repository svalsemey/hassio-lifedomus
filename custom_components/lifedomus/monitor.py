"""SSH monitoring tunnel and XML push dispatcher for Lifedomus.

This module maintains a stable SSH tunnel to the Lifedomus gateway using the
'ld-remote' account on port 51023. It opens a direct-tcpip channel equivalent
to a local forward (-L) targeting 'ld-remote:8090' on the gateway and reads
incoming XML notifications. On each notification, it triggers targeted coordinator
refreshes for the impacted device, debounced per device.

Initial states and regular polling remain handled by the existing platform
coordinators, which expose async_fetch_device_snapshot() helpers.

The SSH host key of the gateway is recorded on the first connection and
required afterwards; another key is refused and raises a repair issue.

Every notification, handled or ignored, and every byte the framer discards are
counted, and the last raw frames of each kind kept, so that diagnostics reveal
the states and devices not supported yet.
"""

import asyncio
from collections import deque
from collections.abc import Callable, Coroutine
from contextlib import suppress
from dataclasses import dataclass, field
from enum import StrEnum
from functools import partial
import logging
from typing import Any, Final, cast

import asyncssh
from defusedxml import ElementTree as ET

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .api import XML_PARSE_ERRORS, LifedomusApi, LifedomusApiError
from .const import (
    CONF_SSH_HOST_KEY,
    LD_CLSID_SYSTEM_VARIABLES,
    LD_MONITOR_SSH_PORT,
    LD_MONITOR_SSH_USER,
    LD_MONITOR_TUNNEL_PORT,
    LD_STATE_ALARM_OPERATINGMODE,
    LD_STATE_ALARM_ZONESTATUS,
    LD_STATE_FLOOR_HEATING,
    LD_STATE_HEATMODE,
    LD_STATE_LED,
    LD_STATE_LIGHT,
    LD_STATE_POSITION_PERCENTAGE,
    LD_STATE_REGULATION_ON,
    LD_STATE_SETPOINT_6POS,
    LD_STATE_SOCKET,
    LD_STATE_TEMPERATURE,
    LD_STATE_TEMPERATURE_AMBIANT,
    LD_STATE_TEMPERATURE_COMFORT,
    LD_STATE_TEMPERATURE_SETPOINT,
    LD_STATE_THERMOSTAT,
    LD_STATE_THERMOSTAT_THERM_MODE,
    LD_STATE_TRIGGERED,
    LD_STATE_VALUE,
    LD_STATE_VALUE_LED_BLUE,
    LD_STATE_VALUE_LED_COLD_WHITE,
    LD_STATE_VALUE_LED_GREEN,
    LD_STATE_VALUE_LED_RED,
    LD_STATE_VALUE_LED_WARM_WHITE,
    PATTERN_DEVICE_KEY,
)
from .data import LifedomusConfigEntry
from .helpers import system_variable_signal
from .repairs import (
    LifedomusIdentityIssue,
    async_create_identity_issue,
    async_delete_identity_issue,
)

# Accepted state CLSIDs for push filtering
ACCEPTED_STATE_CLSIDS: Final[frozenset[str]] = frozenset(
    {
        LD_STATE_ALARM_OPERATINGMODE,
        LD_STATE_ALARM_ZONESTATUS,
        LD_STATE_FLOOR_HEATING,
        LD_STATE_HEATMODE,
        LD_STATE_LED,
        LD_STATE_LIGHT,
        LD_STATE_POSITION_PERCENTAGE,  # Used both for dimmers and covers
        LD_STATE_REGULATION_ON,
        LD_STATE_SETPOINT_6POS,
        LD_STATE_SOCKET,
        LD_STATE_TEMPERATURE,
        LD_STATE_TEMPERATURE_AMBIANT,
        LD_STATE_TEMPERATURE_COMFORT,
        LD_STATE_TEMPERATURE_SETPOINT,
        LD_STATE_THERMOSTAT,
        LD_STATE_THERMOSTAT_THERM_MODE,
        LD_STATE_TRIGGERED,
        LD_STATE_VALUE,
        LD_STATE_VALUE_LED_BLUE,
        LD_STATE_VALUE_LED_COLD_WHITE,
        LD_STATE_VALUE_LED_GREEN,
        LD_STATE_VALUE_LED_RED,
        LD_STATE_VALUE_LED_WARM_WHITE,
    }
)

_LOGGER = logging.getLogger(__name__)

LOG_PREVIEW_MAX_CHARS: Final[int] = 4096
# Bytes ending the name of an XML tag.
TAG_NAME_TERMINATORS: Final[frozenset[int]] = frozenset(b" \t\r\n/>")
READ_CHUNK_SIZE: Final[int] = 65536
RX_MAX_BUFFER_BYTES: Final[int] = 2_000_000
# Minimum delay between two refreshes of a device; the notifications received
# meanwhile are merged into a single refresh at the end of the delay.
REFRESH_COOLDOWN_S: Final[float] = 0.4
# Bounds of the delay before reconnecting, doubled after each failed attempt.
_RECONNECT_DELAY_MIN_S: Final = 2.0
_RECONNECT_DELAY_MAX_S: Final = 300.0
# Bounds of the notification log, per outcome and per kind.
NOTIFICATION_MAX_KINDS: Final[int] = 100
NOTIFICATION_FRAMES_PER_KIND: Final[int] = 5
NOTIFICATION_FRAME_MAX_CHARS: Final[int] = 1000


class NotificationOutcome(StrEnum):
    """Outcome of a notification: handled, or the reason why it was ignored."""

    HANDLED = "handled"
    DISCARDED = "discarded"
    MALFORMED = "malformed"
    NOT_STATE = "not_state"
    UNACCEPTED_STATE = "unaccepted_state"
    UNKNOWN_SYSTEM_VARIABLE = "unknown_system_variable"
    INVALID_DEVICE_KEY = "invalid_device_key"
    UNKNOWN_DEVICE = "unknown_device"


@dataclass(slots=True)
class _NotificationKind:
    """Count and last raw frames of a kind of notification."""

    count: int = 0
    frames: deque[str] = field(
        default_factory=lambda: deque(maxlen=NOTIFICATION_FRAMES_PER_KIND)
    )


class NotificationLog:
    """Bounded log of the notifications received since the monitor started.

    Notifications are grouped per outcome and kind: the device key for handled
    device states and unknown devices, the system variable key for system
    variables, the root element for other roots, the cause for discarded bytes,
    and the state CLSID otherwise. Each kind keeps its count and its last
    NOTIFICATION_FRAMES_PER_KIND raw frames, truncated to
    NOTIFICATION_FRAME_MAX_CHARS. Past NOTIFICATION_MAX_KINDS kinds for an
    outcome, new ones are grouped as 'other'.
    """

    def __init__(self) -> None:
        """Initialize an empty log."""
        self._kinds: dict[NotificationOutcome, dict[str, _NotificationKind]] = {}

    def record(self, outcome: NotificationOutcome, kind: str, frame: str) -> None:
        """Count a notification and keep its raw frame."""
        kinds = self._kinds.setdefault(outcome, {})
        kind = kind or "-"
        if kind not in kinds and len(kinds) >= NOTIFICATION_MAX_KINDS:
            kind = "other"
        notification = kinds.setdefault(kind, _NotificationKind())
        notification.count += 1
        notification.frames.append(frame[:NOTIFICATION_FRAME_MAX_CHARS])

    def kinds(self, outcome: NotificationOutcome) -> list[str]:
        """Return the kinds logged for an outcome, without the 'other' group."""
        return [kind for kind in self._kinds.get(outcome, {}) if kind != "other"]

    def as_dict(
        self, redact: Callable[[str], str]
    ) -> dict[str, dict[str, dict[str, Any]]]:
        """Return the count and last frames of each kind per outcome, frames passed to redact."""
        return {
            outcome: {
                kind: {
                    "count": notification.count,
                    "frames": [redact(frame) for frame in notification.frames],
                }
                for kind, notification in kinds.items()
            }
            for outcome, kinds in self._kinds.items()
        }


class LifedomusMonitor:
    """Maintain an SSH monitoring tunnel and dispatch XML notifications."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: LifedomusConfigEntry,
        api: LifedomusApi,
        host: str,
    ) -> None:
        """Initialize the monitor."""
        self._hass = hass
        self._entry = entry
        self._api = api
        self._host = host
        self._task: asyncio.Task[None] | None = None

        # SSH connection and direct TCP channel to the remote push service
        self._conn: asyncssh.SSHClientConnection | None = None
        self._rdr: asyncssh.SSHReader[bytes] | None = None

        # Both are reset by received data, the only proof that the push service
        # works: a gateway may accept the channel, then close it at once.
        self._reconnect_delay = _RECONNECT_DELAY_MIN_S
        self._loss_logged = False

        # Per-device refresh debouncers, created on the first notification
        self._refreshers: dict[str, Debouncer[Coroutine[Any, Any, None]]] = {}
        self.notifications = NotificationLog()

        # Incremental receive buffer used to frame complete XML documents
        self._rx_buf: bytearray = bytearray()

    async def async_start(self) -> None:
        """Start the background monitor task."""
        if self._task is None:
            self._task = self._entry.async_create_background_task(
                self._hass, self._runner(), "lifedomus_monitor"
            )

    @property
    def is_connected(self) -> bool:
        """Return True while the push channel to the gateway is open."""
        return self._rdr is not None

    def _xml_preview(self, raw: bytes, *, limit: int = LOG_PREVIEW_MAX_CHARS) -> str:
        """Return a safe, size-bounded UTF-8 preview for logs.

        The preview is intended for observability to visualize the incoming
        XML notifications from the SSH tunnel without risking excessive log volume.
        """
        text: str = raw.decode("utf-8", errors="replace")
        if len(text) > limit:
            return f"{text[:limit]}… [truncated]"
        return text

    async def async_stop(self) -> None:
        """Stop the background monitor task and release resources.

        Cancelling the task interrupts any pending connection, channel setup or
        read; the task releases its resources while unwinding. Pending device
        refreshes are cancelled.
        """
        if (task := self._task) is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            self._task = None
        for refresher in self._refreshers.values():
            refresher.async_shutdown()
        self._refreshers.clear()
        await self._close_resources()

    async def _close_resources(self) -> None:
        """Close the SSH connection, and the direct TCP channel with it.

        The channel is not closed on its own: this waits for the gateway to
        confirm, which an unreachable gateway never does.
        """
        self._rdr = None

        if self._conn is not None:
            with suppress(asyncssh.Error, OSError):
                self._conn.close()
                await self._conn.wait_closed()
            self._conn = None

    async def _open_ssh_connection(self) -> asyncssh.SSHClientConnection:
        """Establish and return the SSH connection using the SecureConnect private key.

        The host key recorded for the entry is the only one trusted for the
        gateway host; without a recorded key, the key presented by this
        connection is recorded. Host key algorithms are not narrowed to the type
        of the recorded key, so that a key of another type is refused as
        unverifiable too.
        """
        key_text = await self._api.async_get_monitor_private_key()
        try:
            key = asyncssh.import_private_key(key_text)
        except asyncssh.KeyImportError as err:
            raise LifedomusApiError(
                f"Unusable SecureConnect key returned by {self._host}: {err}"
            ) from err
        host_key = self._entry.data.get(CONF_SSH_HOST_KEY)
        self._conn = await asyncssh.connect(
            self._host,
            port=LD_MONITOR_SSH_PORT,
            username=LD_MONITOR_SSH_USER,
            client_keys=[key],
            known_hosts=(
                None
                if host_key is None
                else asyncssh.import_known_hosts(f"{self._host} {host_key}")
            ),
            server_host_key_algs="default",
            keepalive_interval=30,
            keepalive_count_max=3,
        )
        async_delete_identity_issue(
            self._hass, self._entry, LifedomusIdentityIssue.SSH_HOST_KEY
        )
        if host_key is None and (server_key := self._conn.get_server_host_key()):
            self._hass.config_entries.async_update_entry(
                self._entry,
                data={
                    **self._entry.data,
                    CONF_SSH_HOST_KEY: server_key.export_public_key().decode().strip(),
                },
            )
        _LOGGER.debug(
            "Lifedomus SSH monitor connected to %s:%s",
            self._host,
            LD_MONITOR_SSH_PORT,
        )
        return self._conn

    async def _open_direct_channel(
        self, conn: asyncssh.SSHClientConnection
    ) -> asyncssh.SSHReader[bytes]:
        """Open the direct TCP channel to the remote push service and return its reader.

        The end of a frame interrupted by the loss of the previous channel never
        comes: its beginning is discarded, or it would hide the next frames.
        """
        rdr, _ = await conn.open_connection(
            LD_MONITOR_SSH_USER,
            LD_MONITOR_TUNNEL_PORT,
            encoding=None,  # ensure bytes -> SSHReader[bytes]
        )
        self._log_discarded("interrupted", self._rx_buf)
        self._rx_buf.clear()

        # Without encoding, the channel reads bytes
        self._rdr = cast(asyncssh.SSHReader[bytes], rdr)
        _LOGGER.debug(
            "Lifedomus SSH monitor opened channel to remote %s:%s",
            LD_MONITOR_SSH_USER,
            LD_MONITOR_TUNNEL_PORT,
        )
        return self._rdr

    async def _read_loop(self, rdr: asyncssh.SSHReader[bytes]) -> None:
        """Process the remote stream until the gateway closes the channel."""
        while chunk := await rdr.read(READ_CHUNK_SIZE):
            self._reconnect_delay = _RECONNECT_DELAY_MIN_S
            if self._loss_logged:
                self._loss_logged = False
                _LOGGER.info("Push updates of %s are back", self._host)

            # Keepalive payloads are a single NUL byte; ignore them silently.
            if chunk == b"\x00":
                _LOGGER.debug("Lifedomus tunnel keepalive (NUL) received")
                continue

            self._ingest_chunk(chunk)

    def _log_loss(self, cause: str) -> None:
        """Log a failed or lost connection, as a warning for the first of an outage only."""
        _LOGGER.log(
            logging.DEBUG if self._loss_logged else logging.WARNING,
            "No push updates from %s, its devices are only polled: %s",
            self._host,
            cause,
        )
        self._loss_logged = True

    async def _runner(self) -> None:
        """Keep the SSH tunnel open and read the remote stream until cancelled.

        Failed and lost connections are retried with an exponential backoff,
        reset once data is received. A host key other than the recorded one
        is refused before anything is sent, until the user accepts it through
        the repair issue or the gateway presents the recorded one again.
        """
        while True:
            try:
                # Direct TCP channel over SSH (equivalent to ssh -L ... -> ld-remote:8090)
                rdr = await self._open_direct_channel(await self._open_ssh_connection())
                await self._read_loop(rdr)
            except asyncssh.HostKeyNotVerifiable as err:
                self._log_loss(f"unexpected host key, {err}")
                async_create_identity_issue(
                    self._hass, self._entry, LifedomusIdentityIssue.SSH_HOST_KEY
                )
            except (asyncssh.Error, OSError, LifedomusApiError) as err:
                self._log_loss(repr(err))
            else:
                self._log_loss("channel closed by the gateway")
            finally:
                await self._close_resources()

            await asyncio.sleep(self._reconnect_delay)
            self._reconnect_delay = min(
                self._reconnect_delay * 2, _RECONNECT_DELAY_MAX_S
            )

    @callback
    def _ingest_chunk(self, chunk: bytes) -> None:
        """Accumulate incoming bytes, extract complete XML frames and process them.

        This method:
         - strips NUL bytes appearing inside the stream (defensive),
         - removes non-printable leading noise until the first '<',
         - frames one complete XML document at a time,
         - deserializes each document and dispatches it independently.
        """
        # Drop any stray NUL bytes which may appear between frames
        if b"\x00" in chunk:
            chunk = chunk.replace(b"\x00", b"")

        # Append to the incremental buffer
        self._rx_buf.extend(chunk)

        # Extract and process as many complete XML frames as available
        while True:
            frame = self._pop_next_xml_frame()
            if frame is None:
                break

            # Log a safe preview of the single XML frame
            _LOGGER.debug(
                "Lifedomus tunnel XML frame received (%d bytes):\n%s",
                len(frame),
                self._xml_preview(frame),
            )

            # Process a single notification document; malformed ones are skipped
            self._process_xml_notification(frame.decode("utf-8", errors="replace"))

        # Keep buffer bounded to avoid unbounded growth on long-lived streams
        if len(self._rx_buf) > RX_MAX_BUFFER_BYTES:
            # Drop older half; only the tail may contain an incomplete document
            half = len(self._rx_buf) // 2
            self._log_discarded("overflow", self._rx_buf[:half])
            del self._rx_buf[:half]

    def _log_discarded(self, cause: str, data: bytearray) -> None:
        """Log discarded bytes that are not only whitespace."""
        if text := bytes(data).decode("utf-8", errors="replace").strip():
            self.notifications.record(NotificationOutcome.DISCARDED, cause, text)

    def _prepare_root_start(self, buf: bytearray) -> int | None:
        """Drop what precedes the root start tag and return the index of its '>'.

        Noise, the XML declaration, comments and a document type may precede the
        root. None is returned when the buffer does not hold the whole start tag.
        """
        while (lt := buf.find(b"<")) != -1:
            if lt > 0:
                self._log_discarded("noise", buf[:lt])
                del buf[:lt]
            if (end := self._skip_tag_like_sections(buf, 0)) is None:
                return None
            if end == 0:
                # A root start tag '<name ...>' or '<name/>'
                gt = buf.find(b">")
                return None if gt == -1 else gt
            # An XML declaration may precede every notification.
            if not buf.startswith(b"<?xml"):
                self._log_discarded("skipped", buf[:end])
            del buf[:end]
        return None

    @staticmethod
    def _extract_root_name(buf: bytearray, gt: int) -> bytes | None:
        """Return the root element name between '<' and the first separator, or None if empty."""
        j = 1
        while j < gt and buf[j] not in TAG_NAME_TERMINATORS:
            j += 1
        if j <= 1:
            return None
        return bytes(buf[1:j])

    @staticmethod
    def _is_self_closing(buf: bytearray, gt: int) -> bool:
        """Return True if the root tag is self-closing ('<root .../>')."""
        return gt > 0 and buf[gt - 1] == ord("/")

    @staticmethod
    def _skip_tag_like_sections(buf: bytearray, start: int) -> int | None:
        """Skip comments, CDATA, declarations and processing instructions starting at 'start'.

        Returns the index just after the skipped section, or None if incomplete.
        """
        if buf.startswith(b"<!--", start):
            endc = buf.find(b"-->", start + 4)
            return None if endc == -1 else endc + 3
        if buf.startswith(b"<![CDATA[", start):
            endc = buf.find(b"]]>", start + 9)
            return None if endc == -1 else endc + 3
        if buf.startswith((b"<?", b"<!"), start):
            endc = buf.find(b">", start + 2)
            return None if endc == -1 else endc + 1
        return start

    def _find_matching_close(
        self, buf: bytearray, root_name: bytes, start_pos: int
    ) -> int | None:
        """Return index after the matching closing tag for the given root, or None if incomplete."""
        open_pat = b"<" + root_name
        close_pat = b"</" + root_name + b">"

        pos = start_pos
        depth = 1
        while True:
            next_lt = buf.find(b"<", pos)
            if next_lt == -1:
                return None  # Need more data

            # Skip comments/CDATA/PIs
            skipped = self._skip_tag_like_sections(buf, next_lt)
            if skipped is None:
                return None
            if skipped != next_lt:
                pos = skipped
                continue

            # Closing tag of the root?
            if buf.startswith(close_pat, next_lt):
                end_close = next_lt + len(close_pat)
                depth -= 1
                if depth <= 0:
                    return end_close
                pos = end_close
                continue

            # Move past this tag
            gt2 = buf.find(b">", next_lt + 1)
            if gt2 == -1:
                return None

            # A nested opening tag with the same name increases the depth,
            # unless it is self-closing
            if (
                buf.startswith(open_pat, next_lt)
                and buf[next_lt + len(open_pat)] in TAG_NAME_TERMINATORS
                and buf[gt2 - 1] != ord("/")
            ):
                depth += 1
            pos = gt2 + 1

    def _pop_next_xml_frame(self) -> bytes | None:
        """Return the next complete XML document as bytes, or None if incomplete.

        Framing strategy:
         - Skip leading noise until '<' (defensive against non-printable prefixes),
           including '<' characters that do not start a tag name.
         - Skip the XML declaration, comments and document type before the root.
         - Identify the root start tag and find its matching closing tag with a
           lightweight depth counter when nested tags have the same name.
        """
        buf = self._rx_buf
        result: bytes | None = None

        # Normalize buffer to the root start and find the '>' index; a '<' that
        # does not start a tag name is noise and is dropped
        while (gt := self._prepare_root_start(buf)) is not None and (
            root_name := self._extract_root_name(buf, gt)
        ) is None:
            self._log_discarded("noise", buf[:1])
            del buf[:1]
        if gt is None or root_name is None:
            return None

        # Self-closing single-tag document: '<root .../>'
        if self._is_self_closing(buf, gt):
            end = gt + 1
            result = bytes(buf[:end])
            del buf[:end]
            return result

        # Search for matching closing tag with a lightweight depth counter
        end_close = self._find_matching_close(buf, root_name, gt + 1)
        if end_close is None:
            return None

        result = bytes(buf[:end_close])
        del buf[:end_close]
        return result

    @callback
    def _process_xml_notification(self, xml_text: str) -> None:
        """Process one <State .../> message with strict attribute validation.

        Expected shape:
            <State clsid="CLSID-STATE-..." device_key="DEVC_..."/>
            or
            <State clsid="CLSID-STATE-VALUE" system_variable_key="CLSID-SYSTEM-..."/>

        Rules:
        - Only the root element <State .../> is accepted.
        - 'clsid' must be in ACCEPTED_STATE_CLSIDS.
        - 'device_key' must match PATTERN_DEVICE_KEY, or 'system_variable_key' must be valid.
        - On success, schedule the refresh of this device if a coordinator knows it.

        Every notification is logged in self.notifications with its outcome.
        """
        try:
            root = ET.fromstring(xml_text)
        except XML_PARSE_ERRORS as err:
            _LOGGER.debug("Skipping malformed XML frame: %s", err)
            self.notifications.record(NotificationOutcome.MALFORMED, "", xml_text)
            return

        if root.tag != "State":
            _LOGGER.debug("XML frame ignored (root element is not <State/>)")
            self.notifications.record(NotificationOutcome.NOT_STATE, root.tag, xml_text)
            return

        clsid = root.attrib.get("clsid", "")
        device_key = root.attrib.get("device_key", "")
        system_variable_key = root.attrib.get("system_variable_key", "")

        if clsid not in ACCEPTED_STATE_CLSIDS:
            _LOGGER.debug("State ignored (clsid %s not accepted)", clsid)
            self.notifications.record(
                NotificationOutcome.UNACCEPTED_STATE, clsid, xml_text
            )
            return

        if system_variable_key:
            if system_variable_key not in LD_CLSID_SYSTEM_VARIABLES:
                _LOGGER.debug("System variable %s unknown", system_variable_key)
                self.notifications.record(
                    NotificationOutcome.UNKNOWN_SYSTEM_VARIABLE,
                    system_variable_key,
                    xml_text,
                )
                return
            _LOGGER.debug("System variable notification: %s", system_variable_key)
            self.notifications.record(
                NotificationOutcome.HANDLED, system_variable_key, xml_text
            )
            async_dispatcher_send(
                self._hass,
                system_variable_signal(self._entry.entry_id),
                system_variable_key,
            )
            return

        if not device_key or not PATTERN_DEVICE_KEY.fullmatch(device_key):
            _LOGGER.debug("State ignored (invalid or missing device_key)")
            self.notifications.record(
                NotificationOutcome.INVALID_DEVICE_KEY, clsid, xml_text
            )
            return

        _LOGGER.debug("Notification: %s -> %s", clsid, device_key)

        if not any(
            device_key in coordinator.data
            for coordinator in self._entry.runtime_data.coordinators
        ):
            _LOGGER.debug("State ignored (device %s unknown)", device_key)
            self.notifications.record(
                NotificationOutcome.UNKNOWN_DEVICE, device_key, xml_text
            )
            return

        self.notifications.record(NotificationOutcome.HANDLED, device_key, xml_text)
        if (refresher := self._refreshers.get(device_key)) is None:
            refresher = self._refreshers[device_key] = Debouncer(
                self._hass,
                _LOGGER,
                cooldown=REFRESH_COOLDOWN_S,
                immediate=True,
                function=partial(self._async_refresh_device, device_key),
            )
        refresher.async_schedule_call()

    async def _async_refresh_device(self, device_key: str) -> None:
        """Refresh the device snapshot on every coordinator that knows it."""
        for coordinator in self._entry.runtime_data.coordinators:
            if (
                device_key in coordinator.data
                and (
                    updated := await coordinator.async_fetch_device_snapshot(device_key)
                )
                is not None
            ):
                coordinator.async_set_updated_data(
                    {**coordinator.data, device_key: updated}
                )
