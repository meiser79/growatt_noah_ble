"""Polls the NOAH over BLE and re-applies MQTT/WLAN settings it has forgotten."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import logging
import time
from typing import Any

from bleak.exc import BleakError

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from . import protocol as p
from .client import NoahClient, NoahConnectError, NoahError
from . import proxy
from .const import (
    CONF_AES_IV,
    CONF_AES_KEY,
    CONF_AUTH_KEY,
    FAILED_POLLS_BEFORE_WARNING,
    SESSION_TIMEOUT,
    CONF_ENFORCE,
    CONF_MQTT_HOST,
    CONF_MQTT_PORT,
    CONF_SCAN_INTERVAL,
    CONF_WIFI_PASSWORD,
    CONF_WIFI_SSID,
    DEFAULT_MQTT_PORT,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    OFFLINE_POLLS_BEFORE_RECONNECT,
    CONNECT_RETRY_DELAY,
    WAKE_POLL_THROTTLE,
    WIFI_CHECK_DELAY,
)

_LOGGER = logging.getLogger(__name__)

# the app never asks for more than four parameters at once, so neither do we
INFO_IDS = [p.P_SERIAL, p.P_MAC, p.P_FIRMWARE, p.P_DEVICE_TYPE]
VERSION_IDS = [p.P_MODEL_ID, p.P_HW_VERSION, p.P_SDK_VERSION]
MQTT_IDS = [p.P_MQTT_URL, p.P_MQTT_HOST, p.P_MQTT_PORT]
STATUS_IDS = [p.P_WIFI_STATUS, p.P_CONNECTION_STATE, p.P_WIFI_SIGNAL, p.P_WIFI_SSID]
NETWORK_IDS = [p.P_DHCP_LEASE_0, p.P_AUTH_KEY, p.P_DATA_INTERVAL]

# logbook entries are plain text, so they are translated here; other languages get English
LOGBOOK = {
    "en": {
        "mqtt_restored": "MQTT server restored",
        "mqtt_failed": "MQTT server could not be restored",
        "wifi_resend": "no WLAN, re-sending the WLAN credentials",
        "unreachable": "not reachable via Bluetooth: {error}",
        "reachable": "reachable via Bluetooth again",
    },
    "de": {
        "mqtt_restored": "MQTT-Server wiederhergestellt",
        "mqtt_failed": "MQTT-Server konnte nicht wiederhergestellt werden",
        "wifi_resend": "kein WLAN, Zugangsdaten werden neu gesendet",
        "unreachable": "nicht per Bluetooth erreichbar: {error}",
        "reachable": "wieder per Bluetooth erreichbar",
    },
}

# all NOAHs share one config entry; runtime data maps subentry id -> coordinator
type NoahConfigEntry = ConfigEntry[dict[str, NoahCoordinator]]


def entry_keys(data) -> p.Keys | None:
    """The protocol constants entered by the user, or None if they are missing or malformed."""
    try:
        return p.Keys.from_text(data[CONF_AES_KEY], data[CONF_AES_IV], data[CONF_AUTH_KEY])
    except (KeyError, ValueError):
        return None


@dataclass
class NoahData:
    params: dict[int, str] = field(default_factory=dict)
    mqtt_ok: bool | None = None
    wifi_ok: bool | None = None
    server_ok: bool | None = None
    reachable: bool = False
    last_contact: datetime | None = None
    last_mqtt_fix: datetime | None = None
    last_wifi_fix: datetime | None = None
    last_error: str | None = None


class NoahCoordinator(DataUpdateCoordinator[NoahData]):
    config_entry: NoahConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: NoahConfigEntry, subentry: ConfigSubentry, keys: p.Keys
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {subentry.title}",
            update_interval=timedelta(minutes=entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)),
        )
        self.address: str = subentry.data[CONF_ADDRESS]
        self.subentry_id = subentry.subentry_id
        self.title = subentry.title
        self._keys = keys
        self._failed_polls = 0
        self._warned = False
        self._lock = asyncio.Lock()
        self._offline_polls = 0
        self._next_wake_poll = 0.0
        self._state = NoahData()
        self.data = self._state
        # set by the "Bluetooth polling" switch so the vendor app can connect
        self.polling_enabled = True
        self._unsub_wifi_check = None
        entry.async_on_unload(self._cancel_wifi_check)

    @property
    def _opts(self):
        return self.config_entry.options

    def _desired_mqtt(self) -> tuple[str, str] | None:
        host = self._opts.get(CONF_MQTT_HOST)
        if not host:
            return None
        return host, str(self._opts.get(CONF_MQTT_PORT, DEFAULT_MQTT_PORT))

    def _wifi_credentials(self) -> tuple[str, str] | None:
        ssid = self._opts.get(CONF_WIFI_SSID)
        if not ssid:
            return None
        return ssid, self._opts.get(CONF_WIFI_PASSWORD, "")

    async def _session(self, action):
        """Run `action(client)` in one BLE connection, serialised with all other sessions."""
        ble_device = bluetooth.async_ble_device_from_address(self.hass, self.address, connectable=True)
        if ble_device is None:
            raise NoahError("no connectable Bluetooth scanner receives this NOAH")
        async with self._lock:
            self._next_wake_poll = time.monotonic() + WAKE_POLL_THROTTLE
            _LOGGER.debug("Connecting to NOAH %s", self.address)
            try:
                async with asyncio.timeout(SESSION_TIMEOUT):
                    async with NoahClient(ble_device, self._keys) as client:
                        return await action(client)
            except NoahConnectError:
                # nothing was connected, so retrying soon can't block anyone (e.g. adapter still starting after boot)
                self._next_wake_poll = time.monotonic() + CONNECT_RETRY_DELAY
                raise
            except (BleakError, TimeoutError) as err:
                raise NoahError(f"Bluetooth error: {str(err) or type(err).__name__}") from err
            finally:
                _LOGGER.debug("Disconnected from NOAH %s", self.address)

    def _evaluate(self) -> None:
        params = self._state.params
        desired = self._desired_mqtt()
        self._state.mqtt_ok = desired is None or (
            params.get(p.P_MQTT_URL) == desired[0] and params.get(p.P_MQTT_PORT) == desired[1]
        )
        self._state.wifi_ok = (
            params[p.P_WIFI_STATUS] == p.WIFI_STATUS_OK if p.P_WIFI_STATUS in params else None
        )
        self._state.server_ok = (
            params[p.P_CONNECTION_STATE] in p.CONNECTION_STATES_OK if p.P_CONNECTION_STATE in params else None
        )

    def _update_device(self) -> None:
        """The entities set the device info before anything was read, so fill it in now."""
        registry = dr.async_get(self.hass)
        params = self._state.params
        # each subentry has exactly one device, the NOAH
        for device in dr.async_entries_for_config_entry(registry, self.config_entry.entry_id):
            if device.config_subentry_id != self.subentry_id:
                continue
            registry.async_update_device(
                device.id,
                model=p.model_name(params.get(p.P_DEVICE_TYPE)),
                serial_number=params.get(p.P_SERIAL),
                sw_version=params.get(p.P_FIRMWARE),
                hw_version=params.get(p.P_HW_VERSION),
            )

    async def _poll(self, client: NoahClient) -> None:
        if p.P_SERIAL not in self._state.params:
            self._state.params.update(await client.query(INFO_IDS))
            self._state.params.update(await client.query(VERSION_IDS))
            self._update_device()
        self._state.params.update(await client.query(MQTT_IDS))
        self._state.params.update(await client.query(STATUS_IDS))
        self._state.params.update(await client.query(NETWORK_IDS))
        self._evaluate()

        if not self._opts.get(CONF_ENFORCE, True):
            return

        if not self._state.mqtt_ok:
            _LOGGER.warning(
                "%s uses MQTT server %s:%s, restoring %s:%s",
                self.title,
                self._state.params.get(p.P_MQTT_URL),
                self._state.params.get(p.P_MQTT_PORT),
                *self._desired_mqtt(),
            )
            await self._apply_mqtt(client)
            if self._state.mqtt_ok:
                self._logbook("mqtt_restored")
            else:
                _LOGGER.warning(
                    "%s still reports MQTT server %s:%s after restoring",
                    self.title,
                    self._state.params.get(p.P_MQTT_URL),
                    self._state.params.get(p.P_MQTT_PORT),
                )
                self._logbook("mqtt_failed")

        # only the link to the router is fixed by re-sending the WLAN credentials, not an unreachable server
        self._offline_polls = 0 if self._state.wifi_ok is not False else self._offline_polls + 1
        if self._offline_polls >= OFFLINE_POLLS_BEFORE_RECONNECT and self._wifi_credentials():
            _LOGGER.warning("%s has had no WLAN for %s polls, re-sending WLAN credentials", self.title, self._offline_polls)
            self._logbook("wifi_resend")
            self._offline_polls = 0
            await self._apply_wifi(client)

    async def _apply_mqtt(self, client: NoahClient) -> None:
        host, port = self._desired_mqtt()
        await client.set([(p.P_MQTT_HOST, host), (p.P_MQTT_PORT, port)])
        self._state.params.update(await client.query(MQTT_IDS))
        self._state.last_mqtt_fix = dt_util.utcnow()
        self._evaluate()

    async def _apply_wifi(self, client: NoahClient) -> None:
        # same as the app's network setup; the logger reconnects to the WLAN after this
        ssid, password = self._wifi_credentials()
        await client.set([(p.P_WIFI_SSID, ssid), (p.P_WIFI_PASSWORD, password)])
        self._state.last_wifi_fix = dt_util.utcnow()
        # the status is only meaningful once the logger had time to reconnect
        self._cancel_wifi_check()
        self._unsub_wifi_check = async_call_later(self.hass, WIFI_CHECK_DELAY, self._async_wifi_check)
        self._state.params.update(await client.query([p.P_WIFI_SSID]))
        if self._state.params.get(p.P_WIFI_SSID) != ssid:
            _LOGGER.warning("%s stored WLAN name %r instead of %r", self.title, self._state.params.get(p.P_WIFI_SSID), ssid)

    async def _apply_clock(self, client: NoahClient) -> None:
        # 0x1F does not run: it reads back the last time written, so there is nothing to compare against;
        # the datalogger's own clock starts at 2020-01-01 on every boot
        await client.set([(p.P_DATETIME, dt_util.now().strftime("%Y-%m-%d %H:%M:%S"))])

    @callback
    def _cancel_wifi_check(self) -> None:
        if self._unsub_wifi_check:
            self._unsub_wifi_check()
            self._unsub_wifi_check = None

    async def _async_wifi_check(self, _now) -> None:
        self._unsub_wifi_check = None
        _LOGGER.debug("Checking network status of NOAH %s after re-sending WLAN credentials", self.address)
        await self.async_request_refresh()

    @callback
    def _logbook(self, key: str, **values: Any) -> None:
        # in the language of Home Assistant at the time of the entry, e.g. "de" or "de-CH"
        texts = LOGBOOK.get(self.hass.config.language.split("-")[0], LOGBOOK["en"])
        message = texts[key].format(**values)
        # the logbook integration listens for this event; nothing happens if it is not loaded
        self.hass.bus.async_fire("logbook_entry", {"name": self.title, "message": message, "domain": DOMAIN})

    @callback
    def _async_failed(self, err: NoahError) -> None:
        self._state.reachable = False
        self._state.last_error = str(err)
        self._failed_polls += 1
        _LOGGER.debug("%s: poll %s failed: %s", self.title, self._failed_polls, err)
        if self._failed_polls >= FAILED_POLLS_BEFORE_WARNING and not self._warned:
            self._warned = True
            _LOGGER.warning(
                "%s not reachable via Bluetooth after %s attempts: %s | %s",
                self.title, self._failed_polls, err, proxy.describe(self.hass, self.address),
            )
            self._logbook("unreachable", error=err)

    @callback
    def _async_succeeded(self) -> None:
        if self._warned:
            _LOGGER.warning("%s reachable via Bluetooth again", self.title)
            self._logbook("reachable")
        self._failed_polls = 0
        self._warned = False
        self._state.reachable = True
        self._state.last_error = None
        self._state.last_contact = dt_util.utcnow()

    async def _async_update_data(self) -> NoahData:
        # The NOAH only advertises (and accepts connections) some of the time. An unreachable
        # NOAH is therefore normal: keep the last known values and report it via `reachable`.
        if not self.polling_enabled:
            return self._state
        try:
            await self._session(self._poll)
        except NoahError as err:
            self._async_failed(err)
        else:
            self._async_succeeded()
        return self._state

    @callback
    def async_on_advertisement(
        self, service_info: bluetooth.BluetoothServiceInfoBleak, change: bluetooth.BluetoothChange
    ) -> None:
        """Poll right away when an unreachable NOAH starts advertising, instead of waiting for the interval."""
        if not self.polling_enabled or self._state.reachable or self._lock.locked():
            return
        # also after failed sessions, so a NOAH that won't talk to us isn't hammered with connections
        if time.monotonic() < self._next_wake_poll:
            return
        _LOGGER.debug("NOAH %s advertises, polling now", self.address)
        self.config_entry.async_create_background_task(self.hass, self.async_refresh(), "growatt_noah_ble wake poll")

    async def _run_action(self, action) -> None:
        try:
            await self._session(action)
        except NoahError as err:
            self._state.reachable = False
            self._state.last_error = str(err)
            _LOGGER.warning("%s: action failed: %s | %s", self.title, err, proxy.describe(self.hass, self.address))
            self.async_set_updated_data(self._state)
            raise HomeAssistantError(str(err)) from err
        self._async_succeeded()
        self.async_set_updated_data(self._state)

    async def async_apply_mqtt(self) -> None:
        if not self._desired_mqtt():
            raise HomeAssistantError("No MQTT server configured")
        await self._run_action(self._apply_mqtt)

    async def async_reconnect_wifi(self) -> None:
        if not self._wifi_credentials():
            raise HomeAssistantError("No WLAN credentials configured")
        await self._run_action(self._apply_wifi)

    async def async_sync_clock(self) -> None:
        await self._run_action(self._apply_clock)

    async def async_restart(self) -> None:
        await self._run_action(lambda client: client.restart())
