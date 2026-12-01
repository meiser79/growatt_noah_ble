"""Config flow: pick the NOAH via Bluetooth, enter the protocol keys, then the MQTT/WLAN settings to enforce."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol

from homeassistant.components.bluetooth import (
    BluetoothServiceInfoBleak,
    async_ble_device_from_address,
    async_discovered_service_info,
)
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import callback
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from . import protocol as p
from .client import NoahClient
from .const import (
    CONF_AES_IV,
    CONF_AES_KEY,
    CONF_AUTH_KEY,
    CONF_ENFORCE,
    CONF_MQTT_HOST,
    CONF_MQTT_PORT,
    CONF_SCAN_INTERVAL,
    CONF_WIFI_PASSWORD,
    CONF_WIFI_SSID,
    DEFAULT_MQTT_PORT,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)
from .coordinator import entry_keys

KEY_FIELDS = (CONF_AES_KEY, CONF_AES_IV, CONF_AUTH_KEY)
# not stored: lets the keys be entered while the NOAH is asleep or out of range
SKIP_CHECK = "skip_check"


def _settings_schema(defaults: dict[str, Any]) -> vol.Schema:
    def d(key, fallback=None):
        return {"suggested_value": defaults.get(key, fallback)}

    return vol.Schema(
        {
            vol.Optional(CONF_MQTT_HOST, description=d(CONF_MQTT_HOST)): str,
            vol.Required(CONF_MQTT_PORT, default=defaults.get(CONF_MQTT_PORT, DEFAULT_MQTT_PORT)): NumberSelector(
                NumberSelectorConfig(min=1, max=65535, mode=NumberSelectorMode.BOX)
            ),
            vol.Optional(CONF_WIFI_SSID, description=d(CONF_WIFI_SSID)): str,
            vol.Optional(CONF_WIFI_PASSWORD, description=d(CONF_WIFI_PASSWORD)): TextSelector(
                TextSelectorConfig(type=TextSelectorType.PASSWORD)
            ),
            vol.Required(CONF_ENFORCE, default=defaults.get(CONF_ENFORCE, True)): bool,
            vol.Required(
                CONF_SCAN_INTERVAL, default=defaults.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
            ): NumberSelector(
                NumberSelectorConfig(min=1, max=1440, unit_of_measurement="min", mode=NumberSelectorMode.BOX)
            ),
        }
    )


def _keys_schema(defaults: Mapping[str, Any]) -> vol.Schema:
    secret = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
    return vol.Schema(
        {vol.Required(key, description={"suggested_value": defaults.get(key)}): secret for key in KEY_FIELDS}
        | {vol.Required(SKIP_CHECK, default=defaults.get(SKIP_CHECK, False)): bool}
    )


def _clean(user_input: dict[str, Any]) -> dict[str, Any]:
    out = dict(user_input)
    out[CONF_MQTT_PORT] = int(out[CONF_MQTT_PORT])
    out[CONF_SCAN_INTERVAL] = int(out[CONF_SCAN_INTERVAL])
    return out


def _looks_like_noah(info: BluetoothServiceInfoBleak) -> bool:
    return p.is_growatt_ble(info.service_uuids, info.manufacturer_data)


class NoahConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._address: str | None = None
        self._name: str | None = None
        self._discovered: dict[str, str] = {}
        self._keys: dict[str, str] = {}
        self._serial: str | None = None

    @staticmethod
    @callback
    def async_get_options_flow(config_entry) -> OptionsFlow:
        return NoahOptionsFlow()

    async def async_step_bluetooth(self, discovery_info: BluetoothServiceInfoBleak) -> ConfigFlowResult:
        await self.async_set_unique_id(format_mac(discovery_info.address))
        self._abort_if_unique_id_configured()
        self._address = discovery_info.address
        self._name = discovery_info.name or discovery_info.address
        self.context["title_placeholders"] = {"name": self._name}
        return await self.async_step_keys()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            address = user_input[CONF_ADDRESS].strip().upper()
            await self.async_set_unique_id(format_mac(address))
            self._abort_if_unique_id_configured()
            self._address = address
            self._name = self._discovered.get(address, address)
            return await self.async_step_keys()

        configured = {e.unique_id for e in self._async_current_entries()}
        self._discovered = {
            info.address: f"{info.name or '?'} ({info.address})"
            for info in async_discovered_service_info(self.hass, connectable=True)
            if _looks_like_noah(info) and format_mac(info.address) not in configured
        }
        # in case the NOAH is not recognised, a MAC can always be typed in
        schema = vol.Schema(
            {vol.Required(CONF_ADDRESS): vol.In(self._discovered) if self._discovered else str}
        )
        return self.async_show_form(step_id="user", data_schema=schema)

    async def _check_keys(self, address: str, user_input: dict[str, Any], errors: dict[str, str]) -> bool:
        keys = entry_keys(user_input)
        if keys is None:
            errors["base"] = "invalid_keys"
            return False
        if user_input.get(SKIP_CHECK):
            return True
        ble_device = async_ble_device_from_address(self.hass, address, connectable=True)
        if ble_device is None:
            errors["base"] = "not_in_range"
            return False
        try:
            async with NoahClient(ble_device, keys) as client:
                self._serial = (await client.query([p.P_SERIAL])).get(p.P_SERIAL)
        except Exception:  # noqa: BLE001 - any failure means we could not talk to it, wrong keys included
            errors["base"] = "cannot_connect"
            return False
        return True

    async def async_step_keys(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask for the protocol constants and try them with one connection."""
        errors: dict[str, str] = {}
        if user_input is not None and await self._check_keys(self._address, user_input, errors):
            self._keys = {key: user_input[key] for key in KEY_FIELDS}
            return await self.async_step_settings()

        # a second NOAH needs the same values, so offer those of an existing entry
        defaults = user_input or next(
            (e.data for e in self._async_current_entries(include_ignore=False) if entry_keys(e.data)), {}
        )
        return self.async_show_form(
            step_id="keys",
            data_schema=_keys_schema(defaults),
            description_placeholders={"name": self._name},
            errors=errors,
        )

    async def async_step_settings(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(
                title=f"NOAH {self._serial or self._name}",
                data={CONF_ADDRESS: self._address, **self._keys},
                options=_clean(user_input),
            )

        return self.async_show_form(
            step_id="settings",
            data_schema=_settings_schema({}),
            description_placeholders={"name": self._name},
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """Asked when the entry has no valid protocol keys."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None and await self._check_keys(entry.data[CONF_ADDRESS], user_input, errors):
            return self.async_update_reload_and_abort(
                entry, data_updates={key: user_input[key] for key in KEY_FIELDS}
            )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=_keys_schema(user_input or entry.data),
            description_placeholders={"name": entry.title},
            errors=errors,
        )


class NoahOptionsFlow(OptionsFlow):
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=_clean(user_input))
        return self.async_show_form(step_id="init", data_schema=_settings_schema(dict(self.config_entry.options)))
