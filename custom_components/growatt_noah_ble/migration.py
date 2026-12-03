"""Merge the version 1 config entries (one per NOAH) into one entry with a subentry per NOAH.

Entity ids, unique ids and device ids are kept, so history and automations keep working.
The protocol keys move to the shared entry; if no old entry has valid ones, it asks for them.
"""
from __future__ import annotations

import logging
from types import MappingProxyType

from homeassistant.config_entries import ConfigSubentry
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er

from .const import CONF_AES_IV, CONF_AES_KEY, CONF_AUTH_KEY, DOMAIN, SUBENTRY_NOAH, TITLE
from .coordinator import entry_keys

KEY_FIELDS = (CONF_AES_KEY, CONF_AES_IV, CONF_AUTH_KEY)

_LOGGER = logging.getLogger(__name__)


async def async_migrate_v1(hass: HomeAssistant) -> None:
    entries = hass.config_entries.async_entries(DOMAIN, include_ignore=False)
    old = [e for e in entries if e.version == 1]
    if not old:
        return
    # enabled entries first, so the shared entry and its settings come from an active one
    old.sort(key=lambda e: e.disabled_by is not None)
    parent = next((e for e in entries if e.version >= 2), old[0])
    shared = dict(parent.options)
    # the same for every NOAH; those of the shared entry win, then those of the first old entry that has them
    keys = next(
        ({key: e.data[key] for key in KEY_FIELDS} for e in [parent, *old] if entry_keys(e.data)), {}
    )
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)

    for entry in old:
        if CONF_ADDRESS not in entry.data:
            _LOGGER.error("Cannot migrate %s: no Bluetooth address", entry.title)
            continue
        if dict(entry.options) != shared:
            differing = sorted(k for k in {*shared, *entry.options} if shared.get(k) != entry.options.get(k))
            _LOGGER.warning(
                "Settings of %s differ from the shared ones (%s); the ones of %s are used",
                entry.title, ", ".join(differing), parent.title,
            )
        subentry = next((s for s in parent.subentries.values() if s.unique_id == entry.unique_id), None)
        if subentry is None:
            subentry = ConfigSubentry(
                data=MappingProxyType({CONF_ADDRESS: entry.data[CONF_ADDRESS]}),
                subentry_type=SUBENTRY_NOAH,
                title=entry.title,
                unique_id=entry.unique_id,
            )
            hass.config_entries.async_add_subentry(parent, subentry)

        devices = dr.async_entries_for_config_entry(device_registry, entry.entry_id)
        if entry is parent:
            devices = [d for d in devices if d.config_subentry_id is None]
        entities = [
            e for e in er.async_entries_for_config_entry(entity_registry, entry.entry_id)
            if entry is not parent or e.config_subentry_id is None
        ]
        for entity in entities:
            entity_registry.async_update_entity(
                entity.entity_id, config_entry_id=parent.entry_id, config_subentry_id=subentry.subentry_id
            )
        for device in devices:
            device_registry.async_update_device(
                device.id, new_config_entry_id=parent.entry_id, new_config_subentry_id=subentry.subentry_id
            )
        if entry is not parent:
            await hass.config_entries.async_remove(entry.entry_id)
        _LOGGER.warning("Migrated %s (%s entities) to the shared entry", subentry.title, len(entities))

    if parent.version == 1:
        # the address lives in the subentry now
        hass.config_entries.async_update_entry(
            parent, title=TITLE, data=keys, options=shared, unique_id=DOMAIN, version=2
        )
    elif keys and not entry_keys(parent.data):
        hass.config_entries.async_update_entry(parent, data={**parent.data, **keys})
