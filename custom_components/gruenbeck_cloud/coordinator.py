"""Coordinator for Grünbeck Cloud integration."""
from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timedelta
import json
import logging
import re
from typing import Any

from aiohttp import WSMsgType
from .pygruenbeck_cloud import PyGruenbeckCloud
from .pygruenbeck_cloud.exceptions import (
    PyGruenbeckCloudConnectionClosedError,
    PyGruenbeckCloudConnectionError,
    PyGruenbeckCloudError,
    PyGruenbeckCloudMissingAuthTokenError,
    PyGruenbeckCloudResponseStatusError,
    PyGruenbeckCloudUpdateParameterError,
)
from .pygruenbeck_cloud.models import Device, DeviceError

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    CONF_DEVICE_ID,
    CONF_PARAMETER_INTERVAL,
    CONF_REALTIME_INTERVAL,
    CONF_SCAN_INTERVAL,
    DEFAULT_PARAMETER_INTERVAL,
    DEFAULT_REALTIME_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    EVENT_DEVICE_ALERT,
    REALTIME_INTERVAL_TOLERANCE,
    REALTIME_MESSAGE_TYPES,
    REALTIME_RECONNECT_AFTER,
    REALTIME_TIMEOUT,
    SERVICE_PARAM_PARAMETER,
    SERVICE_PARAM_VALUE,
)
from .helpers import alert_key, unresolved_errors

_LOGGER = logging.getLogger(__name__)

# URLs in error messages may carry access tokens as query parameters
_URL_QUERY = re.compile(r"(\w+://[^\s'\"?]+)\?[^\s'\"]*")


REALTIME_MISSES_WARN = 3


def _merge_daily(old: list[Any] | None, new: list[Any] | None) -> list[Any]:
    """Merge daily usage entries by date, newer source wins."""
    merged = {entry.date: entry for entry in old or []}
    merged.update({entry.date: entry for entry in new or []})
    return sorted(merged.values(), key=lambda entry: entry.date, reverse=True)


def _redact(err: BaseException) -> str:
    """Return the error message without URL query parameters."""
    return _URL_QUERY.sub(r"\1", str(err))


class GruenbeckCloudCoordinator(DataUpdateCoordinator[Device]):
    """Grünbeck Cloud Coordinator.

    Device infos (status, errors) are polled every ``scan_interval``.
    Parameters are fetched every ``parameter_interval``.
    Each update runs status, then (if due) parameters, then (if due) a
    realtime session, one after the other.
    Realtime values are fetched in short sessions every ``realtime_interval``:
    enter realtime mode, wait for the data messages, leave realtime mode again.
    The WebSocket to the Grünbeck cloud stays open between sessions and is
    renewed every REALTIME_RECONNECT_AFTER or when it drops.
    Keeping the device permanently in realtime mode overloads its controller
    (e.g. firmware updates can not be installed).
    """

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
    ) -> None:
        """Initialize Coordinator."""
        self.api = PyGruenbeckCloud(
            username=config_entry.data[CONF_USERNAME],
            password=config_entry.data[CONF_PASSWORD],
        )
        self.api.logger = _LOGGER
        self._device_id = config_entry.data[CONF_DEVICE_ID]

        options = config_entry.options
        self._realtime_interval = timedelta(
            minutes=options.get(CONF_REALTIME_INTERVAL, DEFAULT_REALTIME_INTERVAL)
        )
        self._parameter_interval = timedelta(
            hours=options.get(CONF_PARAMETER_INTERVAL, DEFAULT_PARAMETER_INTERVAL)
        )
        self._last_realtime: datetime | None = None
        self._last_parameters: datetime | None = None
        self._realtime_data = asyncio.Event()
        self._session_types: set[str] = set()
        self._session_active = False
        self._ws_listen_task: asyncio.Task[None] | None = None
        self._ws_connected_at: datetime | None = None
        self._known_alert_keys: set[tuple[int, str, str]] = set()
        self._pending_alerts: list[DeviceError] = []
        self._alerts_initialized = False
        # pureliQ filters of the same account: id -> device info + parameters
        self.filters: dict[str, dict[str, Any]] = {}

        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=timedelta(
                minutes=options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
            ),
        )

    async def disconnect(self) -> None:
        """Close the WebSocket."""
        await self._close_ws()

    async def _update_filters(self) -> None:
        """Fetch pureliQ backwash reminders of the account (cloud only)."""
        try:
            devices = await self.api.api_get("/api/devices")
            filters: dict[str, dict[str, Any]] = {}
            for item in devices if isinstance(devices, list) else []:
                if item.get("series") != "pureliQ":
                    continue
                path = f"/api/devices/{item['id']}"
                info = await self.api.api_get(path)
                if not isinstance(info, dict):
                    continue
                try:
                    info["parameters"] = await self.api.api_get(f"{path}/parameters")
                except PyGruenbeckCloudError:
                    info["parameters"] = {}
                filters[item["id"]] = info
            self.filters = filters
        except (PyGruenbeckCloudError, KeyError, TypeError) as err:
            self.logger.debug("pureliQ filters unavailable: %s", _redact(err))

    @callback
    def consume_pending_alerts(self) -> list[DeviceError]:
        """Return and clear alerts that should be emitted as events."""
        alerts = self._pending_alerts
        self._pending_alerts = []
        return alerts

    def _process_device_alerts(self, device: Device) -> None:
        """Detect new unresolved alerts and notify Home Assistant."""
        unresolved = unresolved_errors(device)
        current_keys = {alert_key(error) for error in unresolved}

        # Seed on first update so reloads don't re-fire existing alerts.
        if not self._alerts_initialized:
            self._known_alert_keys = current_keys
            self._alerts_initialized = True
            return

        for error in unresolved:
            if alert_key(error) in self._known_alert_keys:
                continue
            self.hass.bus.async_fire(
                EVENT_DEVICE_ALERT,
                {
                    "device_id": device.id,
                    "serial_number": device.serial_number,
                    "error_code": error.error_code,
                    "type": error.type,
                    "message": error.message,
                    "description": error.description,
                    "date": error.date.isoformat(),
                },
            )
            self._pending_alerts.append(error)

        self._known_alert_keys = current_keys

    def _realtime_due(self, now: datetime) -> bool:
        """Return True if a realtime session should run in this update.

        Realtime sessions run right after the status update, so the realtime
        interval is effectively a multiple of the status interval. A small
        tolerance absorbs timing jitter of the update scheduler.
        """
        if self._realtime_interval <= timedelta(0):
            return False
        return (
            self._last_realtime is None
            or now - self._last_realtime
            >= self._realtime_interval - REALTIME_INTERVAL_TOLERANCE
        )

    def _parameters_due(self, now: datetime) -> bool:
        """Return True if parameters should be fetched."""
        return (
            self._last_parameters is None
            or now - self._last_parameters >= self._parameter_interval
        )

    async def _realtime_session(self) -> None:
        """Fetch realtime values in a short realtime session."""
        self._session_active = True
        entered = False
        last_error: Exception | None = None
        try:
            for attempt in range(2):
                self._realtime_data.clear()
                self._session_types = set()
                try:
                    if self._ws_needs_reconnect():
                        await self._close_ws()
                    entered = True
                    if self.api.connected:
                        await self.api.enter_sd()
                        await self.api.refresh_sd()
                    else:
                        # connect() opens the WebSocket and sends enter + refresh
                        await self.api.connect()
                        self._ws_connected_at = dt_util.utcnow()
                        self._ws_listen_task = (
                            self.config_entry.async_create_background_task(
                                self.hass, self._ws_listen(), "gruenbeck-cloud-ws"
                            )
                        )
                    await asyncio.wait_for(
                        self._realtime_data.wait(), REALTIME_TIMEOUT.total_seconds()
                    )
                    if getattr(self, "_realtime_misses", 0) >= REALTIME_MISSES_WARN:
                        self.logger.info("Realtime data received again")
                    self._realtime_misses = 0
                    return
                except TimeoutError:
                    self.logger.debug(
                        "No realtime data received (attempt %s)", attempt + 1
                    )
                    last_error = None
                except (
                    PyGruenbeckCloudError,
                    PyGruenbeckCloudConnectionError,
                    PyGruenbeckCloudConnectionClosedError,
                    PyGruenbeckCloudResponseStatusError,
                ) as err:
                    self.logger.debug(
                        "Realtime session failed (attempt %s): %s",
                        attempt + 1,
                        _redact(err),
                    )
                    last_error = err
                # The connection may be stale or broken: reconnect once and retry
                await self._close_ws()
            # Single missed sessions are normal (cloud/device busy) and the
            # next session fills the values again: only warn when it repeats.
            self._realtime_misses = getattr(self, "_realtime_misses", 0) + 1
            log = (
                self.logger.warning
                if self._realtime_misses >= REALTIME_MISSES_WARN
                else self.logger.debug
            )
            if last_error is not None:
                log(
                    "Realtime session failed (%s in a row): %s",
                    self._realtime_misses,
                    _redact(last_error),
                )
            else:
                log(
                    "No realtime data received from Grünbeck cloud (%s in a row)",
                    self._realtime_misses,
                )
        finally:
            self._session_active = False
            if entered and self.api.device:
                try:
                    await self.api.leave_sd()
                except PyGruenbeckCloudError as err:
                    self.logger.debug("Unable to leave realtime mode: %s", _redact(err))

    def _ws_needs_reconnect(self) -> bool:
        """Return True if the open WebSocket should be renewed."""
        return (
            self.api.connected
            and self._ws_connected_at is not None
            and dt_util.utcnow() - self._ws_connected_at >= REALTIME_RECONNECT_AFTER
        )

    async def _ws_listen(self) -> None:
        """Listen on the WebSocket until it is closed."""
        # pylint: disable-next=protected-access
        ws = self.api._ws_client  # noqa: SLF001
        try:
            while ws is not None and not ws.closed:
                msg = await ws.receive()
                if msg.type == WSMsgType.TEXT:
                    # SignalR terminates every message with 0x1E
                    for part in msg.data.split("\x1e"):
                        if part.strip():
                            self._handle_ws_message(part)
                elif msg.type in (
                    WSMsgType.CLOSE,
                    WSMsgType.CLOSED,
                    WSMsgType.CLOSING,
                    WSMsgType.ERROR,
                ):
                    self.logger.debug("WebSocket closed: %s", msg.type)
                    break
        finally:
            await self._reset_ws_session()

    async def _close_ws(self) -> None:
        """Close the WebSocket and stop listening."""
        task = self._ws_listen_task
        self._ws_listen_task = None
        if task and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await self._reset_ws_session()

    async def _reset_ws_session(self) -> None:
        """Drop the WebSocket session.

        pygruenbeck_cloud reuses a closed ClientSession on reconnect,
        so drop it to get a fresh one for the next connection.
        """
        self._ws_connected_at = None
        # pylint: disable=protected-access
        session = self.api._ws_session  # noqa: SLF001
        self.api._ws_session = None  # noqa: SLF001
        self.api._ws_client = None  # noqa: SLF001
        # pylint: enable=protected-access
        if session is not None and not session.closed:
            await session.close()

    @callback
    def _handle_ws_message(self, raw: str) -> None:
        """Handle a SignalR message from the WebSocket."""
        try:
            data = json.loads(raw)
        except ValueError:
            self.logger.debug("Skipping invalid WebSocket message: %s", raw)
            return
        # type 1 = invocation with data; pings (type 6) and the handshake
        # ({}) carry no values
        if not isinstance(data, dict) or data.get("type") != 1 or not self.api.device:
            return
        try:
            device = self.api.device.update_from_ws_response(data=data)
        except PyGruenbeckCloudError as err:
            self.logger.debug("Skipping WebSocket message: %s", err)
            return
        if self._session_active:
            for argument in data.get("arguments") or []:
                if isinstance(argument, dict) and argument.get("type"):
                    self._session_types.add(argument["type"])
            if self._session_types >= REALTIME_MESSAGE_TYPES:
                self._realtime_data.set()
        self.async_set_updated_data(device)

    async def service_get_device_salt_measurements(
        self, call: ServiceCall
    ) -> ServiceResponse:
        """Service to get Salt measurements."""
        device = await self.api.get_device_salt_measurements()
        if device.salt is None:
            return {"entries": []}

        return {
            "entries": [
                {
                    "date": item.date.isoformat(),
                    "value": item.value,
                }
                for item in device.salt
            ],
        }

    async def service_get_device_water_measurements(
        self, call: ServiceCall
    ) -> ServiceResponse:
        """Service to get Water measurements."""
        device = await self.api.get_device_water_measurements()
        if device.water is None:
            return {"entries": []}

        return {
            "entries": [
                {
                    "date": item.date.isoformat(),
                    "value": item.value,
                }
                for item in device.water
            ],
        }

    async def service_regenerate(self, call: ServiceCall) -> None:
        """Service to start manual regeneration."""
        await self.api.regenerate()

    async def service_change_settings(self, call: ServiceCall) -> None:
        """Service for update device settings."""
        data = {
            call.data[SERVICE_PARAM_PARAMETER]: call.data[SERVICE_PARAM_VALUE],
        }

        await self.update_device_infos_parameters(data)

    async def update_device_infos_parameters(self, data: dict[str, Any]) -> None:
        """Update Device parameters."""
        try:
            self.data = await self.api.update_device_infos_parameters(data)
        except PyGruenbeckCloudUpdateParameterError as err:
            raise HomeAssistantError(err) from err
        self._last_parameters = dt_util.utcnow()

    @callback
    def async_set_updated_data(self, data: Device) -> None:
        """Manually update data from WebSocket, avoid stopping refresh interval."""
        self.data = data
        self.last_update_success = True
        self._process_device_alerts(data)

        self.logger.debug(
            "Manually updated %s data",
            self.name,
        )
        self.async_update_listeners()

    async def _async_update_data(self) -> Device:
        """Update regularly data from API."""
        self.logger.debug(
            "Regularly updated %s data",
            self.name,
        )
        now = dt_util.utcnow()

        try:
            if not self.api.device:
                await self.api.set_device_from_id(self._device_id)
            device = await self.api.get_device_infos()
            if self._parameters_due(now):
                device = await self.api.get_device_infos_parameters()
                self._last_parameters = now
                # Daily water/salt history (cloud data, no device load)
                try:
                    # Device infos carry the last days, the measurement
                    # endpoints sometimes only today: merge both by date.
                    info_water = list(device.water or [])
                    info_salt = list(device.salt or [])
                    await self.api.get_device_water_measurements()
                    await self.api.get_device_salt_measurements()
                    if self.api.device is not None:
                        device = self.api.device
                        device.water = _merge_daily(info_water, device.water)
                        device.salt = _merge_daily(info_salt, device.salt)
                except PyGruenbeckCloudError as err:
                    self.logger.debug(
                        "Daily measurements unavailable: %s", _redact(err)
                    )
                await self._update_filters()
        except PyGruenbeckCloudMissingAuthTokenError as err:
            raise ConfigEntryAuthFailed(
                "Authentication with Grünbeck Cloud failed"
            ) from err
        except (
            Exception,
            IndexError,
            KeyError,
            PyGruenbeckCloudResponseStatusError,
        ) as err:
            raise UpdateFailed(f"Unable to get data from API: {_redact(err)}") from err

        # Realtime values are optional: a failing realtime session must not
        # make the whole device unavailable (errors are handled inside).
        if self._realtime_due(now):
            self._last_realtime = now
            await self._realtime_session()

        self._process_device_alerts(device)
        return device
