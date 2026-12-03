"""Growatt NOAH 2000 configuration over Bluetooth LE."""
from __future__ import annotations

from homeassistant.components import bluetooth
from homeassistant.const import CONF_ADDRESS, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN, SUBENTRY_NOAH
from .coordinator import NoahConfigEntry, NoahCoordinator, entry_keys
from .migration import async_migrate_v1

PLATFORMS = [Platform.BINARY_SENSOR, Platform.BUTTON, Platform.SENSOR, Platform.SWITCH]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    # runs before any config entry is set up, so old entries can be merged safely
    await async_migrate_v1(hass)
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: NoahConfigEntry) -> bool:
    # version 1 entries are merged in async_setup; one still being version 1 here means that failed
    return entry.version >= 2


async def async_setup_entry(hass: HomeAssistant, entry: NoahConfigEntry) -> bool:
    # no initial refresh: the first advertisement of a NOAH triggers a poll, after the
    # polling switch has restored its state
    keys = entry_keys(entry.data)
    if keys is None:
        # asks for them via re-authentication
        raise ConfigEntryAuthFailed("the protocol keys are missing")
    coordinators = {
        subentry.subentry_id: NoahCoordinator(hass, entry, subentry, keys)
        for subentry in entry.subentries.values()
        if subentry.subentry_type == SUBENTRY_NOAH and CONF_ADDRESS in subentry.data
    }
    entry.runtime_data = coordinators
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    for coordinator in coordinators.values():
        entry.async_on_unload(
            bluetooth.async_register_callback(
                hass,
                coordinator.async_on_advertisement,
                bluetooth.BluetoothCallbackMatcher(address=coordinator.address, connectable=True),
                bluetooth.BluetoothScanningMode.ACTIVE,
            )
        )
    # also fires when a NOAH is added or removed
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: NoahConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _async_reload(hass: HomeAssistant, entry: NoahConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
