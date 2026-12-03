"""Config flow: one shared entry with the protocol keys and the MQTT/WLAN settings, one subentry per NOAH."""
from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

import voluptuous as vol

from homeassistant.components.bluetooth import (
    BluetoothServiceInfoBleak,
    async_ble_device_from_address,
    async_discovered_service_info,
)
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentry,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant, callback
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
    SUBENTRY_NOAH,
    TITLE,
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


def _shared_entry(hass: HomeAssistant) -> ConfigEntry | None:
    return next((e for e in hass.config_entries.async_entries(DOMAIN, include_ignore=False)), None)


def _configured(hass: HomeAssistant) -> set[str]:
    entry = _shared_entry(hass)
    return {s.unique_id for s in entry.subentries.values()} if entry else set()


def _discovered(hass: HomeAssistant) -> dict[str, str]:
    configured = _configured(hass)
    return {
        info.address: f"{info.name or '?'} ({info.address})"
        for info in async_discovered_service_info(hass, connectable=False)
        if p.is_growatt_ble(info.service_uuids, info.manufacturer_data)
        and format_mac(info.address) not in configured
    }


def _address_schema(discovered: dict[str, str]) -> vol.Schema:
    # in case the NOAH is not recognised, a MAC can always be typed in
    return vol.Schema({vol.Required(CONF_ADDRESS): vol.In(discovered) if discovered else str})


def _subentry_data(address: str, name: str) -> dict[str, Any]:
    return {
        "data": {CONF_ADDRESS: address},
        "subentry_type": SUBENTRY_NOAH,
        "title": f"NOAH {name}",
        "unique_id": format_mac(address),
    }


async def _check_keys(
    hass: HomeAssistant, address: str | None, user_input: dict[str, Any], errors: dict[str, str]
) -> str | None:
    """Validate the keys and, unless skipped, try them with one connection.

    Returns the serial number read from the NOAH, "" if nothing was read, or None on failure.
    """
    keys = entry_keys(user_input)
    if keys is None:
        errors["base"] = "invalid_keys"
        return None
    # without a NOAH there is nothing to connect to
    if user_input.get(SKIP_CHECK) or address is None:
        return ""
    ble_device = async_ble_device_from_address(hass, address, connectable=True)
    if ble_device is None:
        errors["base"] = "not_in_range"
        return None
    try:
        async with NoahClient(ble_device, keys) as client:
            return (await client.query([p.P_SERIAL])).get(p.P_SERIAL) or ""
    except Exception:  # noqa: BLE001 - any failure means we could not talk to it, wrong keys included
        errors["base"] = "cannot_connect"
        return None


class NoahConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 2

    def __init__(self) -> None:
        self._address: str | None = None
        self._name: str | None = None
        self._found: dict[str, str] = {}
        self._keys: dict[str, str] = {}

    @staticmethod
    @callback
    def async_get_options_flow(config_entry) -> OptionsFlow:
        return NoahOptionsFlow()

    @classmethod
    @callback
    def async_get_supported_subentry_types(cls, config_entry: ConfigEntry) -> dict[str, type[ConfigSubentryFlow]]:
        return {SUBENTRY_NOAH: NoahSubentryFlow}

    async def async_step_bluetooth(self, discovery_info: BluetoothServiceInfoBleak) -> ConfigFlowResult:
        await self.async_set_unique_id(format_mac(discovery_info.address))
        if self.unique_id in _configured(self.hass):
            return self.async_abort(reason="already_configured")
        # ignored discoveries are config entries of their own
        self._abort_if_unique_id_configured()
        self._address = discovery_info.address
        self._name = discovery_info.name or discovery_info.address
        self.context["title_placeholders"] = {"name": self._name}
        return await self.async_step_confirm()

    async def async_step_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is None:
            self._set_confirm_only()
            return self.async_show_form(step_id="confirm", description_placeholders={"name": self._name})
        return await self._async_add()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if _shared_entry(self.hass):
            return self.async_abort(reason="use_add_device")
        if user_input is not None:
            self._address = user_input[CONF_ADDRESS].strip().upper()
            # a pending discovery of the same NOAH must not block adding it by hand
            await self.async_set_unique_id(format_mac(self._address), raise_on_progress=False)
            label = self._found.get(self._address)
            self._name = label.split(" (")[0] if label else self._address
            return await self.async_step_keys()
        self._found = _discovered(self.hass)
        return self.async_show_form(step_id="user", data_schema=_address_schema(self._found))

    async def _async_add(self) -> ConfigFlowResult:
        """Add the NOAH to the shared entry, or set up the shared entry first."""
        entry = _shared_entry(self.hass)
        if entry is None:
            return await self.async_step_keys()
        if format_mac(self._address) in _configured(self.hass):
            return self.async_abort(reason="already_configured")
        data = _subentry_data(self._address, self._name)
        data["data"] = MappingProxyType(data["data"])
        self.hass.config_entries.async_add_subentry(entry, ConfigSubentry(**data))
        return self.async_abort(reason="device_added")

    async def async_step_keys(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask for the protocol constants and try them with one connection."""
        errors: dict[str, str] = {}
        if user_input is not None:
            serial = await _check_keys(self.hass, self._address, user_input, errors)
            if serial is not None:
                self._keys = {key: user_input[key] for key in KEY_FIELDS}
                self._name = serial or self._name
                return await self.async_step_settings()

        return self.async_show_form(
            step_id="keys",
            data_schema=_keys_schema(user_input or {}),
            description_placeholders={"name": self._name},
            errors=errors,
        )

    async def async_step_settings(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is None:
            return self.async_show_form(step_id="settings", data_schema=_settings_schema({}))
        # another flow may have created the shared entry while this form was open
        if _shared_entry(self.hass):
            return await self._async_add()
        await self.async_set_unique_id(DOMAIN, raise_on_progress=False)
        return self.async_create_entry(
            title=TITLE,
            data=self._keys,
            options=_clean(user_input),
            subentries=[_subentry_data(self._address, self._name)],
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """Asked when the shared entry has no valid protocol keys."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            # the keys are the same for every NOAH, so trying one of them is enough
            address = next(
                (s.data[CONF_ADDRESS] for s in entry.subentries.values() if CONF_ADDRESS in s.data), None
            )
            if await _check_keys(self.hass, address, user_input, errors) is not None:
                return self.async_update_reload_and_abort(
                    entry, data_updates={key: user_input[key] for key in KEY_FIELDS}
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=_keys_schema(user_input or entry.data),
            description_placeholders={"name": entry.title},
            errors=errors,
        )


class NoahSubentryFlow(ConfigSubentryFlow):
    """The "Add NOAH" button of the integration."""

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        found = _discovered(self.hass)
        if user_input is not None:
            address = user_input[CONF_ADDRESS].strip().upper()
            if format_mac(address) in _configured(self.hass):
                return self.async_abort(reason="already_configured")
            label = found.get(address)
            data = _subentry_data(address, label.split(" (")[0] if label else address)
            return self.async_create_entry(title=data["title"], data=data["data"], unique_id=data["unique_id"])
        return self.async_show_form(step_id="user", data_schema=_address_schema(found))


class NoahOptionsFlow(OptionsFlow):
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=_clean(user_input))
        return self.async_show_form(step_id="init", data_schema=_settings_schema(dict(self.config_entry.options)))
