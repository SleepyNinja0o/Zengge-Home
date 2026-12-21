"""Diagnostic sensors for the Zengge mesh connection."""
from __future__ import annotations

import logging

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import StateType
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .zengge_mesh import ZenggeMesh

_LOGGER = logging.getLogger(__name__)

SENSOR_TYPES: tuple[SensorEntityDescription, ...] = (
    SensorEntityDescription(
        key='connected_device',
        name="Zengge mesh",
        icon="mdi:bluetooth-audio",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key='last_rssi_check',
        name="Zengge mesh last RSSI check",
        device_class=SensorDeviceClass.TIMESTAMP,
        icon="mdi:calendar-clock",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key='last_connection',
        name="Zengge mesh last connection",
        device_class=SensorDeviceClass.TIMESTAMP,
        icon="mdi:calendar-clock",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
)


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback):
    mesh: ZenggeMesh = entry.runtime_data
    async_add_entities(ZenggeMeshSensor(mesh, description) for description in SENSOR_TYPES)


class ZenggeMeshSensor(CoordinatorEntity[ZenggeMesh], SensorEntity):
    """Diagnostic information about the mesh connection."""

    def __init__(self, coordinator: ZenggeMesh, description: SensorEntityDescription):
        super().__init__(coordinator)
        self.entity_description = description
        self._mesh = coordinator

        self._attr_unique_id = self._mesh.identifier + self.entity_description.key
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, self._mesh.identifier)})

    @property
    def available(self) -> bool:
        # These sensors describe the connection itself, so they stay available
        # (showing "no device") while the mesh can't be reached.
        return True

    @property
    def native_value(self) -> StateType:
        return self._mesh.state.get(self.entity_description.key)
