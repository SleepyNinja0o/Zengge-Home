"""Zengge integration."""
from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_DEVICES, EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant
from homeassistant.helpers import device_registry as dr

from .const import CONF_MESH_KEY, CONF_MESH_NAME, CONF_MESH_PASSWORD
from .zengge_mesh import ZenggeMesh

PLATFORMS = [Platform.SENSOR, Platform.LIGHT]

_LOGGER = logging.getLogger(__name__)

type ZenggeConfigEntry = ConfigEntry[ZenggeMesh]


async def async_setup_entry(hass: HomeAssistant, entry: ZenggeConfigEntry) -> bool:
    """Set up zengge light via a config (flow) entry."""
    _LOGGER.debug('Setting up config entry %s with %d devices', entry.entry_id, len(entry.data[CONF_DEVICES]))

    mesh = ZenggeMesh(
        hass,
        entry,
        entry.data[CONF_MESH_NAME],
        entry.data[CONF_MESH_PASSWORD],
        entry.data[CONF_MESH_KEY],
        entry.data[CONF_DEVICES],
    )
    entry.runtime_data = mesh

    # Register the mesh itself as a device so the lights can link to it (via_device_id).
    hub = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(entry.domain, mesh.identifier)},
        name='Zengge Mesh',
        manufacturer='Zengge',
        model='Bluetooth Mesh',
    )
    mesh.hub_device_id = hub.id

    async def _async_stop(_event: Event) -> None:
        await mesh.async_shutdown()

    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _async_stop))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Connect in the background: the lights may be out of range, which must not
    # block or fail setup. Entities stay unavailable until the mesh is reached.
    entry.async_create_background_task(hass, mesh.async_refresh(), f'{entry.domain} first connect')

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ZenggeConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        await entry.runtime_data.async_shutdown()
    return unload_ok
