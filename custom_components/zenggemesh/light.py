"""Platform for light integration."""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_RGB_COLOR,
    ColorMode,
    LightEntity,
)
from homeassistant.const import CONF_DEVICES, CONF_MAC, CONF_NAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_FIRMWARE, CONF_MANUFACTURER, CONF_MESH_ID, CONF_MODEL, DOMAIN
from .zengge_mesh import ZenggeMesh

_LOGGER = logging.getLogger(__name__)

#: Color temperature range of the lights. The device CCT scale is 0-100, mapped
#: as in the original mired code: 0 = coldest (MAX_KELVIN), 100 = warmest (MIN_KELVIN).
MIN_KELVIN = 2700
MAX_KELVIN = 6500
#: Device brightness range (percent).
DEVICE_MIN_BRIGHTNESS = 1
DEVICE_MAX_BRIGHTNESS = 100


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback):
    mesh: ZenggeMesh = entry.runtime_data
    lights = []
    for device in entry.data[CONF_DEVICES]:
        type_string = device.get('type') or ''
        # Skip non lights
        if 'light' not in type_string:
            continue

        has_color = 'color' in type_string
        has_temperature = 'temperature' in type_string
        if has_color or has_temperature:
            # BRIGHTNESS/ONOFF may not be combined with other modes; RGB and
            # COLOR_TEMP already include brightness.
            supported_color_modes = {mode for mode, present in (
                (ColorMode.RGB, has_color), (ColorMode.COLOR_TEMP, has_temperature)) if present}
        elif 'dimming' in type_string:
            supported_color_modes = {ColorMode.BRIGHTNESS}
        else:
            supported_color_modes = {ColorMode.ONOFF}

        lights.append(ZenggeLight(
            mesh,
            device.get(CONF_MAC),
            int(device[CONF_MESH_ID]),
            device[CONF_NAME],
            supported_color_modes,
            _known(device.get(CONF_MANUFACTURER)) or 'Zengge',
            _known(device.get(CONF_MODEL)),
            _known(device.get(CONF_FIRMWARE)),
        ))
        _LOGGER.debug('Setup light [%s] %s', device[CONF_MESH_ID], device[CONF_NAME])

    async_add_entities(lights)


def _known(value: str | None) -> str | None:
    """Drop the 'unknown' placeholder older versions stored for missing cloud fields."""
    return None if value in (None, '', 'unknown') else value


def convert_value_to_available_range(value, min_from, max_from, min_to, max_to) -> int:
    normalized = (value - min_from) / (max_from - min_from)
    new_value = min(
        round((normalized * (max_to - min_to)) + min_to),
        max_to,
    )
    return max(new_value, min_to)


def kelvin_to_device(kelvin: int) -> int:
    """HA Kelvin -> device CCT scale 0-100 (0 = coldest, 100 = warmest)."""
    return convert_value_to_available_range(kelvin, MAX_KELVIN, MIN_KELVIN, 0, 100)


def device_to_kelvin(value: int) -> int:
    """Device CCT scale 0-100 -> HA Kelvin."""
    return convert_value_to_available_range(value, 100, 0, MIN_KELVIN, MAX_KELVIN)


def brightness_to_device(brightness: int) -> int:
    return convert_value_to_available_range(brightness, 0, 255, DEVICE_MIN_BRIGHTNESS, DEVICE_MAX_BRIGHTNESS)


def device_to_brightness(value: int) -> int:
    return convert_value_to_available_range(value, 0, DEVICE_MAX_BRIGHTNESS, 0, 255)


class ZenggeLight(CoordinatorEntity[ZenggeMesh], LightEntity):
    """A Zengge mesh light."""

    _attr_min_color_temp_kelvin = MIN_KELVIN
    _attr_max_color_temp_kelvin = MAX_KELVIN

    def __init__(self, coordinator: ZenggeMesh, mac: str | None, mesh_id: int, name: str,
                 supported_color_modes: set[ColorMode], manufacturer: str | None, model: str | None,
                 firmware: str | None):
        """Initialize an Zengge MESH Light."""
        super().__init__(coordinator)
        self._mesh = coordinator
        self._mac = mac
        self._mesh_id = mesh_id

        self._attr_name = name
        self._attr_unique_id = "zenggemesh-%s" % self._mesh_id
        self._attr_supported_color_modes = supported_color_modes
        # A light that is on must always report a supported color mode.
        self._attr_color_mode = (
            ColorMode.COLOR_TEMP if ColorMode.COLOR_TEMP in supported_color_modes
            else next(iter(supported_color_modes))
        )
        if model and 'Spot' in model:
            self._attr_icon = 'mdi:wall-sconce-flat'

        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self._attr_unique_id)},
            name=name,
            manufacturer=manufacturer,
            model=model.replace('_', ' ') if model else None,
            sw_version=firmware,
            via_device_id=coordinator.hub_device_id,
        )

        #: None = no status received yet / light offline -> unavailable
        self._state: bool | None = None
        #: Last known device brightness, 1-100; used for color temperature commands.
        self._device_brightness = DEVICE_MAX_BRIGHTNESS

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._mesh.register_device_callback(self._mesh_id, self.status_callback))

    @callback
    def _handle_coordinator_update(self) -> None:
        """No action here, state comes in through status_callback."""

    @property
    def available(self) -> bool:
        """Return True if entity is available."""
        return self._state is not None

    @property
    def is_on(self) -> bool | None:
        """Return true if light is on."""
        return self._state

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Instruct the light to turn on."""
        _LOGGER.debug('[%s] Turn on %s', self.unique_id, kwargs)
        status: dict[str, Any] = {'state': True}

        if ATTR_BRIGHTNESS in kwargs:
            self._device_brightness = brightness_to_device(kwargs[ATTR_BRIGHTNESS])
            status['brightness'] = self._device_brightness
            # Show what was asked for, not the value rounded through the 1-100 device scale.
            status['ha_brightness'] = kwargs[ATTR_BRIGHTNESS]

        if ATTR_RGB_COLOR in kwargs:
            red, green, blue = kwargs[ATTR_RGB_COLOR]
            await self._mesh.async_set_color(self._mesh_id, red, green, blue)
            status.update(color_mode='rgb', red=red, green=green, blue=blue)
            if ATTR_BRIGHTNESS in kwargs:
                await self._mesh.async_set_brightness(self._mesh_id, self._device_brightness)

        elif ATTR_COLOR_TEMP_KELVIN in kwargs:
            device_temp = kelvin_to_device(kwargs[ATTR_COLOR_TEMP_KELVIN])
            # The CCT command carries the brightness, so no separate brightness command.
            await self._mesh.async_set_white_temperature(self._mesh_id, device_temp, self._device_brightness)
            status.update(color_mode='white', white_temperature=device_temp)

        elif ATTR_BRIGHTNESS in kwargs:
            await self._mesh.async_set_brightness(self._mesh_id, self._device_brightness)

        else:
            await self._mesh.async_on(self._mesh_id)

        self.status_callback(status)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Instruct the light to turn off."""
        _LOGGER.debug('[%s] Turn off', self.unique_id)
        await self._mesh.async_off(self._mesh_id)
        self.status_callback({'state': False})

    @callback
    def status_callback(self, status: dict) -> None:
        """Apply a (partial) status from the mesh or from a command we sent."""
        if 'state' in status:
            self._state = status['state']

        if status.get('brightness'):  # 0 means off; keep the last brightness
            self._device_brightness = status['brightness']
            self._attr_brightness = status.get('ha_brightness', device_to_brightness(status['brightness']))

        color_mode = status.get('color_mode')
        if color_mode == 'rgb' and ColorMode.RGB in self.supported_color_modes:
            self._attr_color_mode = ColorMode.RGB
        elif color_mode == 'white':
            if ColorMode.COLOR_TEMP in self.supported_color_modes:
                self._attr_color_mode = ColorMode.COLOR_TEMP
            elif ColorMode.BRIGHTNESS in self.supported_color_modes:
                self._attr_color_mode = ColorMode.BRIGHTNESS

        if all(key in status for key in ('red', 'green', 'blue')):
            self._attr_rgb_color = (status['red'], status['green'], status['blue'])
        if status.get('white_temperature') is not None:
            self._attr_color_temp_kelvin = device_to_kelvin(status['white_temperature'])

        _LOGGER.debug('[%s][%s] mode[%s] Status callback: %s', self.unique_id, self.name, self._attr_color_mode, status)

        if self.hass is not None and self.entity_id is not None:
            self.async_write_ha_state()
