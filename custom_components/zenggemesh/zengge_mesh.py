"""Zengge Mesh handler"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta

import homeassistant.util.dt as dt_util
from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

try:  # Home Assistant 2026.10+: logged at info level, as lights out of range are not an error
    from homeassistant.helpers.update_coordinator import UpdateFailedUnreachable
except ImportError:
    UpdateFailedUnreachable = UpdateFailed

from .const import DOMAIN
from .zenggemeshlight import LINK_ERRORS, ZenggeMeshLight

_LOGGER = logging.getLogger(__name__)

UPDATE_INTERVAL = timedelta(seconds=30)
#: Max time for connecting (incl. bleak-retry-connector retries) to one light.
CONNECT_TIMEOUT = 60
#: Max time for a status request, including waiting for a running command.
STATUS_TIMEOUT = 20
#: Time the mesh gets to send status notifications after a status request.
STATUS_SETTLE_TIME = 2
#: A light that sent no status for this long is marked unavailable.
OFFLINE_AFTER = timedelta(seconds=90)


class ZenggeMesh(DataUpdateCoordinator):
    """Keeps one Bluetooth connection into the mesh and talks to all lights through it.

    There is a single place that (re)connects: ``_async_connect_device``, guarded by
    ``_connect_lock``. It is used by the periodic update, by commands when the link is
    down, and (via a refresh request) right after the link drops.
    """

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, mesh_name: str, mesh_password: str,
                 mesh_long_term_key: str, devices: list[dict]):
        """
        Args :
            hass: HomeAssistance core
            entry: The config entry this mesh belongs to
            mesh_name: The mesh name as a string
            mesh_password: The mesh password as a string
            mesh_long_term_key: The new long term key as a string
            devices: The device list stored in the config entry
        """
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
        )

        self._mesh_name = mesh_name
        self._mesh_password = mesh_password
        self._mesh_long_term_key = mesh_long_term_key

        self._connected_bluetooth_device: ZenggeMeshLight | None = None
        self._connect_lock = asyncio.Lock()
        self._shutdown = False
        #: Device registry id of the mesh "hub" device, set by async_setup_entry.
        self.hub_device_id: str | None = None

        self._state = {
            'last_rssi_check': None,
            'last_connection': None,
            'connected_device': None,
        }

        self._devices: dict[int, dict] = {}
        for device in devices:
            mesh_id = int(device['mesh_id'])
            self._devices[mesh_id] = {
                'mac': device['mac'].upper() if device.get('mac') else None,
                'name': device.get('name', str(mesh_id)),
                'callback': None,
                'last_update': None,
                'rssi': None,
            }

    @property
    def mesh_name(self) -> str:
        return self._mesh_name

    @property
    def identifier(self) -> str:
        return 'zengge_mesh.' + self._mesh_name

    @property
    def state(self):
        return self._state

    @callback
    def register_device_callback(self, mesh_id: int, callback_func: Callable[[dict], None]) -> CALLBACK_TYPE:
        """Route status updates for ``mesh_id`` to ``callback_func``; returns an unregister function."""
        self._devices[mesh_id]['callback'] = callback_func

        @callback
        def _unregister() -> None:
            if self._devices[mesh_id]['callback'] is callback_func:
                self._devices[mesh_id]['callback'] = None

        return _unregister

    def is_connected(self) -> bool:
        return self._connected_bluetooth_device is not None and self._connected_bluetooth_device.is_connected

    # ------------------------------------------------------------------ polling

    async def _async_update_data(self):
        if self._shutdown:
            raise UpdateFailed('Mesh is shutting down')

        # A broken link is replaced right away (second attempt) rather than at the next poll,
        # because the lights are unavailable - and can't be controlled - until we reconnect.
        for attempt in range(2):
            if not self.is_connected() and not await self._async_connect_device():
                self._mark_all_unavailable()
                raise UpdateFailedUnreachable('Could not connect to any Zengge light in Bluetooth range')

            device = self._connected_bluetooth_device
            try:
                async with asyncio.timeout(STATUS_TIMEOUT):
                    await device.requestStatus()
                break
            except LINK_ERRORS as err:
                _LOGGER.info('[%s] Requesting status failed, dropping connection - [%s] %s',
                             self.mesh_name, type(err).__name__, err)
                await self._async_connection_lost(device)
                if attempt:
                    raise UpdateFailed(f'Requesting status failed: {err}') from err

        # Give mesh time to gather status updates
        await asyncio.sleep(STATUS_SETTLE_TIME)

        offline_before = dt_util.now() - OFFLINE_AFTER
        for mesh_id, device_info in self._devices.items():
            _LOGGER.debug('[%s][%s] RSSI: %s; last update: %s', self.mesh_name, device_info['name'],
                          device_info['rssi'], device_info['last_update'])
            if device_info['last_update'] is not None and device_info['last_update'] < offline_before:
                _LOGGER.info('[%s][%s][%d] No status for %s, marking unavailable',
                             self.mesh_name, device_info['name'], mesh_id, OFFLINE_AFTER)
                device_info['last_update'] = None
                self._send_to_device(mesh_id, {'state': None})

        return dict(self._state)

    # ------------------------------------------------------------------ status

    @callback
    def mesh_status_callback(self, status):
        mesh_id = status.get('mesh_id')
        if mesh_id not in self._devices:
            _LOGGER.debug('[%s] Status feedback of unknown device - [%s]', self.mesh_name, mesh_id)
            return

        _LOGGER.debug('[%s][%s][%d] mesh_status_callback(%s)',
                      self.mesh_name, self._devices[mesh_id]['name'], mesh_id, status)
        self._devices[mesh_id]['last_update'] = dt_util.now()
        self._send_to_device(mesh_id, status)

    @callback
    def _send_to_device(self, mesh_id: int, status: dict) -> None:
        if (callback_func := self._devices[mesh_id]['callback']) is not None:
            callback_func(status)

    @callback
    def _mark_all_unavailable(self) -> None:
        for mesh_id, device_info in self._devices.items():
            device_info['last_update'] = None
            self._send_to_device(mesh_id, {'state': None})

    # ------------------------------------------------------------------ commands

    async def _async_command(self, command: Callable[[ZenggeMeshLight], Awaitable[None]]) -> None:
        """Run a command on the connected light, connecting first and retrying once on a link error."""
        last_error: Exception | None = None
        for _ in range(2):
            if self._shutdown:
                raise HomeAssistantError('Zengge mesh is shutting down')
            if not self.is_connected() and not await self._async_connect_device():
                raise HomeAssistantError('Could not connect to any Zengge light in Bluetooth range')
            device = self._connected_bluetooth_device
            try:
                await command(device)
                return
            except LINK_ERRORS as err:
                last_error = err
                _LOGGER.info('[%s] Command failed, reconnecting - [%s] %s', self.mesh_name, type(err).__name__, err)
                await self._async_connection_lost(device)
        raise HomeAssistantError(f'Zengge command failed: {last_error}') from last_error

    async def async_on(self, mesh_id: int):
        await self._async_command(lambda device: device.on(mesh_id))

    async def async_off(self, mesh_id: int):
        await self._async_command(lambda device: device.off(mesh_id))

    async def async_set_color(self, mesh_id: int, r: int, g: int, b: int):
        await self._async_command(lambda device: device.setColor(r, g, b, mesh_id))

    async def async_set_brightness(self, mesh_id: int, brightness: int):
        await self._async_command(lambda device: device.setBrightness(brightness, mesh_id))

    async def async_set_white_temperature(self, mesh_id: int, white_temperature: int, brightness: int):
        await self._async_command(lambda device: device.setWhiteTemperature(white_temperature, brightness, mesh_id))

    # ------------------------------------------------------------------ connection

    def _update_rssi(self) -> None:
        """Read the RSSI of every light from Home Assistant's Bluetooth advertisement cache."""
        seen = {
            service_info.address.upper(): service_info.rssi
            for service_info in bluetooth.async_discovered_service_info(self.hass, connectable=True)
        }
        for device_info in self._devices.values():
            device_info['rssi'] = seen.get(device_info['mac']) if device_info['mac'] else None
        self._state['last_rssi_check'] = dt_util.now()

    async def _async_connect_device(self) -> bool:
        """Connect to the light with the best signal. Returns True when connected."""
        async with self._connect_lock:
            if self.is_connected():
                return True
            if self._shutdown:
                return False

            self._update_rssi()
            candidates = sorted(
                (info for info in self._devices.values() if info['rssi'] is not None),
                key=lambda info: info['rssi'],
                reverse=True,
            )
            if not candidates:
                _LOGGER.info('[%s] None of the lights is advertising to a connectable Bluetooth adapter', self.mesh_name)

            for device_info in candidates:
                device = ZenggeMeshLight(
                    device_info['mac'],
                    self._mesh_name,
                    self._mesh_password,
                    hass=self.hass,
                    disconnect_callback=self._on_device_disconnected,
                    status_callback=self.mesh_status_callback,
                )
                _LOGGER.info('[%s][%s][%s] Trying to connect (RSSI %s)',
                             self.mesh_name, device_info['name'], device_info['mac'], device_info['rssi'])
                try:
                    async with asyncio.timeout(CONNECT_TIMEOUT):
                        await device.connect()
                except Exception as err:
                    _LOGGER.info('[%s][%s][%s] Failed to connect, trying next device - [%s] %s',
                                 self.mesh_name, device_info['name'], device_info['mac'], type(err).__name__, err)
                    continue

                if self._shutdown:
                    await device.disconnect()
                    return False

                self._connected_bluetooth_device = device
                self._state['connected_device'] = device_info['name']
                self._state['last_connection'] = dt_util.now()
                _LOGGER.info('[%s][%s][%s] Connected', self.mesh_name, device_info['name'], device_info['mac'])
                self.async_update_listeners()
                return True

            self.async_update_listeners()
            return False

    @callback
    def _on_device_disconnected(self, device: ZenggeMeshLight) -> None:
        """Bluetooth link dropped (called by the light's disconnect callback)."""
        if device is not self._connected_bluetooth_device:
            return  # An old connection; the current one is fine.
        self._connection_gone()

        async def _async_reconnect() -> None:
            await device.disconnect()  # release the dropped client
            if not self._shutdown:
                # Reconnect now rather than at the next poll.
                await self.async_request_refresh()

        self.config_entry.async_create_background_task(self.hass, _async_reconnect(), f'{DOMAIN} reconnect')

    async def _async_connection_lost(self, device: ZenggeMeshLight) -> None:
        """We found the link to be broken: close it and mark the mesh disconnected."""
        if device is self._connected_bluetooth_device:
            self._connection_gone()
        await device.disconnect()

    @callback
    def _connection_gone(self) -> None:
        _LOGGER.info('[%s] Lost connection to the mesh', self.mesh_name)
        self._connected_bluetooth_device = None
        self._state['connected_device'] = None
        self._mark_all_unavailable()
        self.async_update_listeners()

    async def _disconnect_current_device(self):
        device, self._connected_bluetooth_device = self._connected_bluetooth_device, None
        self._state['connected_device'] = None
        if device is not None:
            await device.disconnect()
        self.async_update_listeners()

    async def async_shutdown(self):
        """Stop polling and close the Bluetooth connection (on unload and on Home Assistant stop)."""
        _LOGGER.debug('[%s] Shutdown mesh', self.mesh_name)
        self._shutdown = True
        await super().async_shutdown()
        await self._disconnect_current_device()
