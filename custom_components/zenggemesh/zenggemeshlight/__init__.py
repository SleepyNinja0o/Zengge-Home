#!!!The majority of this code was reused from the home-assistant-awox project developed by fsaris. Huge shoutout to him for all his hard work on this!!!

from __future__ import annotations

import asyncio
import logging
import math
import struct
from collections.abc import Callable
from os import urandom

from bleak import BleakClient
from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection
from homeassistant.components import bluetooth

from . import packetutils as pckt

# Commands :

#: Set mesh groups.
#: Data : 3 bytes
C_MESH_GROUP = 0xd7

#: Set the mesh id. The light will still answer to the 0 mesh id. Calling the
#: command again replaces the previous mesh id.
#: Data : the new mesh id, 2 bytes in little endian order
C_MESH_ADDRESS = 0xe0
C_MESH_RESET = 0xe3

#: On/Off command. Data : [0x01] and one byte 0, 1
#: Brightness command. Data : [0x02], one byte 0x1 to 0x64, and one byte for dimming target
#:   Dimming targets:
#     0x01 Set RGB and keep WC
#     0x02 Set WC, keep RGB
#     0x03 Set RGB and WC brightness
#     0x04 Set RGB and turn off WC
#     0x05 Set WC, turn off RGB
#     0x06 According to the current situation, the lights are set
#: Increasing brightness command. Data: [0x03] and one byte for brightness percentage 0x1 to 0x64 (0 or > 100, default increase by 10%)
#: Decreasing brightness command. Data: [0x04] and one byte for brightness percentage 0x1 to 0x64 (0 or > 100, default decrease by 10%)
C_POWER = 0xd0

#SN - Data: 4 bytes : [Change Mode] [Value1] [Value2] [Value3]
#  Change mode of light (RGB, Warm, CCT/Lum, AuxLight, ColorTemp/Lum/AuxLight)
#    0x60 is the mode for static RGB (Value1,Value2,Value3 stand for RGB values 0-255)
#    0x61 stands for static warm white (Value1 represents warm white value 0-255)
#    0x62 stands for color temp/luminance (Value1 represents CCT scale value 0-100, Value2 represents luminance value 0-100)
#    0x63 stands for auxiliary light (Value1 represents aux light brightness)
#    0x64 stands for color temp value + aux light (Value1 represents CCT ratio value 1-100, Value 2 represents luminance value 0-100, Value 3 represents aux luminance value 0-100)
C_COLOR = 0xe2
C_COLOR_RGB = 0x60
C_COLOR_WARMWHITE = 0x61
C_COLOR_CCTLUM = 0x62
C_COLOR_AUX = 0x63
C_COLOR_CCTLUMAUX = 0x64

#: 7 bytes [Year-Low][Year-High][Month][Day][Hours][Minutes][Seconds]
C_TIME = 0xe4

#: 7 bytes [Year-Low][Year-High][Month][Day][Hours][Minutes][Seconds]
#: Data to Retrieve [0x10]
C_GET_TIME = 0xe8

OPCODE_SETCOLOR = 0xe2
OPCODE_SETCCT = 0xf4
OPCODE_SETSTATE = 0xd0
OPCODE_SETBRIGHTNESS = 0xd0
OPCODE_SETFLASH = 0xd2

OPCODE_GET_STATUS = 0xda        #Request current light/device status
OPCODE_STATUS_RECEIVED = 0xdb    #Response of light/device status request
OPCODE_NOTIFICATION_RECEIVED = 0xdc  #State notification
OPCODE_RESPONSE = 0xdc

STATEACTION_POWER = 0x01
STATEACTION_BRIGHTNESS = 0x02
STATEACTION_INCREASEBRIGHTNESS = 0x03
STATEACTION_DECREASEBRIGHTNESS = 0x04

COLORMODE_RGB = 0x60
COLORMODE_WARMWHITE = 0x61
COLORMODE_CCT = 0x62
COLORMODE_AUX = 0x63
COLORMODE_CCTAUX = 0x64

DIMMINGTARGET_RGBKWC = 0x01 #Set RGB, Keep WC
DIMMINGTARGET_WCKRGB = 0x02 #Set WC, Keep RGB
DIMMINGTARGET_RGBWC = 0x03  #Set RGB & WC
DIMMINGTARGET_RGBOWC = 0x04 #Set RGB, WC Off
DIMMINGTARGET_WCORGB = 0x05 #Set WC, RGB Off
DIMMINGTARGET_AUTO = 0x06   #Set lights according to situation

PAIR_CHAR_UUID = '00010203-0405-0607-0809-0a0b0c0d1914'
COMMAND_CHAR_UUID = '00010203-0405-0607-0809-0a0b0c0d1912'
STATUS_CHAR_UUID = '00010203-0405-0607-0809-0a0b0c0d1911'
OTA_CHAR_UUID = '00010203-0405-0607-0809-0a0b0c0d1913'

MANUFACTURER_UUID = "0000{0:x}-0000-1000-8000-00805f9b34fb".format(0x2A29)
FIRMWARE_REV_UUID = "0000{0:x}-0000-1000-8000-00805f9b34fb".format(0x2A26)
HARDWARE_REV_UUID = "0000{0:x}-0000-1000-8000-00805f9b34fb".format(0x2A27)
MODEL_NBR_UUID = "0000{0:x}-0000-1000-8000-00805f9b34fb".format(0x2A24)

#: Max time a single GATT read/write may take before the link is considered dead.
GATT_TIMEOUT = 5
#: Connection attempts made by bleak-retry-connector for one device.
CONNECT_ATTEMPTS = 2

#: Errors that mean the Bluetooth link to the device is unusable.
LINK_ERRORS = (BleakError, TimeoutError, ConnectionError, OSError, EOFError)

logger = logging.getLogger(__name__)


class ZenggeColor:
    def __new__(cls):
        raise TypeError("This is a static class and cannot be initialized.")

    @staticmethod
    def _normal_round(n):
        if n - math.floor(n) < 0.5:
            return math.floor(n)
        return math.ceil(n)

    @staticmethod
    def _clamp(value, min_value, max_value):
        return max(min_value, min(max_value, value))

    @staticmethod
    def _saturate(value):
        return ZenggeColor._clamp(value, 0.0, 1.0)

    @staticmethod
    def _hue_to_rgb(h):
        r = abs(h * 6.0 - 3.0) - 1.0
        g = 2.0 - abs(h * 6.0 - 2.0)
        b = 2.0 - abs(h * 6.0 - 4.0)
        return ZenggeColor._saturate(r), ZenggeColor._saturate(g), ZenggeColor._saturate(b)

    @staticmethod
    def _hsl_to_rgb(h, s=1, l=.5):
        h = (h/360)
        r, g, b = ZenggeColor._hue_to_rgb(h)
        c = (1.0 - abs(2.0 * l - 1.0)) * s
        r = round((r - 0.5) * c + l,4) * 255
        g = round((g - 0.5) * c + l,4) * 255
        b = round((b - 0.5) * c + l,4) * 255
        if (r >= 250):
            r = 255
        if (g >= 250):
            g = 255
        if (b >= 250):
            b = 255
        return round(r), round(g), round(b)

    @staticmethod
    def _h360_to_h255(h360):
        if h360 <= 180:
            return ZenggeColor._normal_round((h360*254)/360)
        else:
            return ZenggeColor._normal_round((h360*255)/360)

    @staticmethod
    def _h255_to_h360(h255):
        if h255 <= 128:
            return ZenggeColor._normal_round((h255*360)/254)
        else:
            return ZenggeColor._normal_round((h255*360)/255)

    @staticmethod
    def decode(color):
        return ZenggeColor._hsl_to_rgb(ZenggeColor._h255_to_h360(color))


class ZenggeMeshLight:
    """One Bluetooth connection into the mesh, made through a single light.

    All GATT traffic goes through ``self._lock`` so only one operation is on the
    air at a time, and every operation has a timeout. Any link error tears the
    connection down; reconnecting is the caller's job (see ZenggeMesh), so there
    is exactly one reconnect path.
    """

    def __init__(
        self,
        mac: str,
        mesh_name: str = "ZenggeMesh",
        mesh_password: str = "ZenggeTechnology",
        mesh_id: int = 0x0211,
        hass=None,
        disconnect_callback: Callable[["ZenggeMeshLight"], None] | None = None,
        status_callback: Callable[[dict], None] | None = None,
    ):
        """
        Args :
            mac: The light's MAC address as a string in the form AA:BB:CC:DD:EE:FF
            mesh_name: The mesh name as a string.
            mesh_password: The mesh password as a string.
            mesh_id: The mesh id (address)
            disconnect_callback: Called (once) when an established connection is lost.
            status_callback: Called with each parsed status notification.
        """
        self.mac = mac.upper()
        self.mesh_id = mesh_id
        self.hass = hass
        self.mesh_name = mesh_name
        self.mesh_password = mesh_password
        self.status_callback = status_callback
        self._disconnect_callback = disconnect_callback

        self.client: BleakClient | None = None
        self.session_key = None
        self._notify_enabled = False
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------ connection

    async def connect(self) -> None:
        """Connect, log into the mesh and enable notifications.

        Raises on any failure, after cleaning up the half-open connection.
        """
        assert len(self.mesh_name.encode()) <= 16, "mesh_name can hold max 16 bytes"
        assert len(self.mesh_password.encode()) <= 16, "mesh_password can hold max 16 bytes"

        ble_device = bluetooth.async_ble_device_from_address(self.hass, self.mac, connectable=True)
        if ble_device is None:
            raise BleakError(f"{self.mac} is not currently seen by any connectable Bluetooth adapter")

        async with self._lock:
            try:
                logger.debug("[%s][%s] Connecting", self.mesh_name, self.mac)
                self.client = await establish_connection(
                    BleakClientWithServiceCache,
                    ble_device,
                    self.mac,
                    disconnected_callback=self._on_disconnected,
                    max_attempts=CONNECT_ATTEMPTS,
                    ble_device_callback=lambda: bluetooth.async_ble_device_from_address(
                        self.hass, self.mac, connectable=True) or ble_device,
                )
                logger.debug("[%s][%s] Connected, logging into mesh", self.mesh_name, self.mac)
                await self._mesh_login()
                await self._enable_notify()
                await self._write(STATUS_CHAR_UUID, b'\x01')
            except BaseException:
                # Also on cancellation: never leave a half-open connection behind.
                await self._teardown()
                raise

        logger.info("[%s][%s] Connected to mesh", self.mesh_name, self.mac)

    async def _mesh_login(self) -> None:
        session_random = urandom(8)
        message = pckt.make_pair_packet(self.mesh_name.encode(), self.mesh_password.encode(), session_random)
        await self._write(PAIR_CHAR_UUID, bytes(message))
        await asyncio.sleep(0.3)
        async with asyncio.timeout(GATT_TIMEOUT):
            reply = await self.client.read_gatt_char(PAIR_CHAR_UUID)

        if reply[0] == 0xd:
            self.session_key = pckt.make_session_key(
                self.mesh_name.encode(), self.mesh_password.encode(), session_random, reply[1:9])
            return
        if reply[0] == 0xe:
            raise ConnectionError(
                f'{self.mac} rejected the mesh credentials. Did you re-pair it to the Hao Deng app '
                'with a different account?')
        raise ConnectionError(f'{self.mac} returned an unexpected pair reply: {bytes(reply).hex()}')

    async def _enable_notify(self) -> None:  #Huge thanks to '@cocoto' for helping me figure out this issue with Zengge!
        await self._write(STATUS_CHAR_UUID, self._packet(0x01, b''))
        await asyncio.sleep(.3)
        async with asyncio.timeout(GATT_TIMEOUT):
            try:
                await self.client.start_notify(STATUS_CHAR_UUID, self._handleNotification)
            except BleakError as err:
                if 'client config descriptor' not in str(err) or not await self._start_notify_without_cccd():
                    raise
        self._notify_enabled = True
        logger.debug('[%s][%s] Notify enabled', self.mesh_name, self.mac)

    async def _start_notify_without_cccd(self) -> bool:
        """Subscribe on an ESPHome Bluetooth proxy without writing a CCCD.

        Telink lights have no client config descriptor on the status characteristic; they
        enable notifications through the 0x01 write instead. Recent ESPHome proxies insist on
        writing that descriptor and undo the subscription when it is missing, so register
        the subscription on the proxy directly. Returns False when not on such a proxy.
        """
        backend = getattr(self.client, '_backend', None)
        proxy = getattr(backend, '_client', None)
        address = getattr(backend, '_address_as_int', None)
        cancels = getattr(backend, '_notify_cancels', None)
        start = getattr(proxy, 'bluetooth_gatt_start_notify', None)
        characteristic = self.client.services.get_characteristic(STATUS_CHAR_UUID)
        if address is None or not isinstance(cancels, dict) or not callable(start) or characteristic is None:
            return False
        logger.debug('[%s][%s] No CCCD on status characteristic, subscribing on proxy only',
                     self.mesh_name, self.mac)
        handle = characteristic.handle
        cancels[handle] = await start(
            address, handle, lambda _handle, data: self._handleNotification(characteristic, data), GATT_TIMEOUT
        )
        return True

    def _on_disconnected(self, client: BleakClient) -> None:
        if client is not self.client:
            return  # A client this object already replaced or tore down.
        # client.is_connected is already False here, so judge by our own session state.
        was_connected = self.session_key is not None and self._notify_enabled
        self.session_key = None
        self._notify_enabled = False
        logger.info('[%s][%s] Bluetooth connection lost', self.mesh_name, self.mac)
        if was_connected and self._disconnect_callback:
            self._disconnect_callback(self)

    async def _teardown(self) -> None:
        """Disconnect without taking the lock (callers hold it or must not wait for it)."""
        self.session_key = None
        self._notify_enabled = False
        client, self.client = self.client, None
        if client is None:
            return
        try:
            async with asyncio.timeout(GATT_TIMEOUT * 2):
                await client.disconnect()
        except Exception as err:
            logger.debug('[%s][%s] Disconnect failed: [%s] %s', self.mesh_name, self.mac, type(err).__name__, err)

    async def disconnect(self) -> None:
        """Close the connection on purpose (no disconnect callback is fired)."""
        logger.debug('[%s][%s] Disconnecting', self.mesh_name, self.mac)
        # Don't wait for the lock: a hung operation must not block disconnecting.
        await self._teardown()

    @property
    def is_connected(self) -> bool:
        return bool(
            self.session_key is not None
            and self.client is not None
            and self.client.is_connected
            and self._notify_enabled
        )

    # ------------------------------------------------------------------ low level IO

    async def _write(self, uuid: str, data: bytes, response: bool = True) -> None:
        async with asyncio.timeout(GATT_TIMEOUT):
            await self.client.write_gatt_char(uuid, data, response)

    def _packet(self, command: int, data: bytes, dest: int | None = None) -> bytes:
        if dest is None:
            dest = self.mesh_id
        return bytes(pckt.make_command_packet(self.session_key, self.mac, dest, command, data))

    async def send_packet(self, command, data, dest=None, withResponse=True, uuid=COMMAND_CHAR_UUID):
        """
        Args:
            command: The command, as a number.
            data: The parameters for the command, as bytes.
            dest: The destination mesh id, as a number. If None, this lightbulb's
                mesh id will be used.

        Raises ConnectionError when not connected. A link error closes the
        connection and is raised to the caller.
        """
        async with self._lock:
            if not self.is_connected:
                raise ConnectionError(f'{self.mac} is not connected')
            logger.debug('[%s][%s] Writing command %#x data %s to %s', self.mesh_name, self.mac, command, data.hex(), dest)
            try:
                await self._write(uuid, self._packet(command, data, dest), withResponse)
            except LINK_ERRORS:
                await self._teardown()
                raise

    async def requestStatus(self):
        """Ask every light in the mesh to report its status (arrives as notifications)."""
        async with self._lock:
            if not self.is_connected:
                raise ConnectionError(f'{self.mac} is not connected')
            try:
                #Zengge can't use Status request to receive device details, need notification requests
                await self._write(STATUS_CHAR_UUID, b'\x01')
            except LINK_ERRORS:
                await self._teardown()
                raise

    # ------------------------------------------------------------------ notifications

    def _handleNotification(self, cHandle, data):
        if self.session_key is None:
            logger.debug('[%s][%s] Ignoring notification received without an active session', self.mesh_name, self.mac)
            return

        message = pckt.decrypt_packet(self.session_key, self.mac, bytes(data))
        if message is None:
            logger.debug('[%s][%s] Failed to decrypt notification %s', self.mesh_name, self.mac, bytes(data).hex())
            return
        logger.debug('[%s][%s] Received notification %s', self.mesh_name, self.mac, bytes(message).hex())

        for status in self._parseStatusResult(message):
            if self.status_callback:
                try:
                    self.status_callback(status)
                except Exception:
                    logger.exception('[%s][%s] Status callback failed for %s', self.mesh_name, self.mac, status)

    @staticmethod
    def _parse_device_status(device_data, status_type: str) -> dict | None:
        mesh_address, connected, brightness, mode, value = device_data
        if mesh_address == 0:
            return None
        if mesh_address == 255:  #Mesh Address of Wi-Fi Bridge
            return {'type': status_type, 'mesh_id': mesh_address, 'state': connected != 0}

        status = {
            'type': status_type,
            'mesh_id': mesh_address,
            'state': brightness != 0 if connected != 0 else None,
            'brightness': brightness,
        }
        if mode in (63, 42):
            status['color_mode'] = 'rgb'
            #Converts from 1 value(hue) to RGB
            status['red'], status['green'], status['blue'] = ZenggeColor.decode(value)
        else:
            status['color_mode'] = 'white'
            status['white_temperature'] = value
        return status

    def _parseStatusResult(self, data) -> list[dict]:
        if len(data) < 20:
            logger.debug('[%s][%s] Ignoring short packet %s', self.mesh_name, self.mac, bytes(data).hex())
            return []
        command = data[7]
        if command == OPCODE_STATUS_RECEIVED:  #This does not return any useful status info, only that the device is online
            logger.debug('[%s][%s] OPCODE_STATUS_RECEIVED from %s', self.mesh_name, self.mac, data[3])
            return []
        if command != OPCODE_NOTIFICATION_RECEIVED:
            logger.debug('[%s][%s] Unknown command [%s]', self.mesh_name, self.mac, command)
            return []

        #Each notification can include info for 2 devices
        statuses = []
        for offset, status_type in ((10, 'status'), (15, 'notification')):
            status = self._parse_device_status(struct.unpack('BBBBB', data[offset:offset + 5]), status_type)
            if status:
                logger.debug('[%s][%s] Parsed status: %s', self.mesh_name, self.mac, status)
                statuses.append(status)
        return statuses

    # ------------------------------------------------------------------ commands

    async def setColor(self, red, green, blue, dest=None):
        """
        Args :
            red, green, blue: between 0 and 0xff
        """
        await self.send_packet(OPCODE_SETCOLOR, bytes([0xFF, COLORMODE_RGB, red, green, blue]), dest)

    async def setBrightness(self, brightness, dest=None):
        """
        Args :
            brightness: between 0x1 and 0x64, applied to whichever channel is active
        """
        await self.send_packet(OPCODE_SETSTATE, bytes([0xFF, STATEACTION_BRIGHTNESS, brightness, DIMMINGTARGET_AUTO]), dest)

    # The old API had two names for the same command.
    setColorBrightness = setBrightness
    setWhiteBrightness = setBrightness

    async def setWhiteTemperature(self, temp, brightness, dest=None):
        """
        Args :
            temp: between 0 and 0x64
            brightness: between 0x1 and 0x64
        """
        await self.send_packet(OPCODE_SETCOLOR, bytes([0xFF, COLORMODE_CCT, temp, brightness]), dest)

    async def on(self, dest=None):
        """ Turns the light on.
        """
        await self.send_packet(OPCODE_SETSTATE, bytes([0xFF, STATEACTION_POWER, 1]), dest)

    async def off(self, dest=None):
        """ Turns the light off.
        """
        await self.send_packet(OPCODE_SETSTATE, bytes([0xFF, STATEACTION_POWER, 0]), dest)

    async def setMeshId(self, mesh_id):
        """
        Sets the mesh id.

        Args :
            mesh_id: as a number.
        """
        await self.send_packet(C_MESH_ADDRESS, struct.pack("<H", mesh_id))
        self.mesh_id = mesh_id

    async def resetMesh(self):
        """
        Restores the default name and password. Will disconnect the device.
        """
        await self.send_packet(C_MESH_RESET, b'\x00')

    async def setMesh(self, new_mesh_name, new_mesh_password, new_mesh_long_term_key) -> bool:
        """
        Sets or changes the mesh network settings.

        Args :
            new_mesh_name: The new mesh name as a string, 16 bytes max.
            new_mesh_password: The new mesh password as a string, 16 bytes max.
            new_mesh_long_term_key: The new long term key as a string, 16 bytes max.

        Returns :
            True on success.
        """
        assert len(new_mesh_name.encode()) <= 16, "new_mesh_name can hold max 16 bytes"
        assert len(new_mesh_password.encode()) <= 16, "new_mesh_password can hold max 16 bytes"
        assert len(new_mesh_long_term_key.encode()) <= 16, "new_mesh_long_term_key can hold max 16 bytes"
        async with self._lock:
            if not self.is_connected:
                raise ConnectionError(f'{self.mac} is not connected')
            for prefix, value in ((0x4, new_mesh_name), (0x5, new_mesh_password), (0x6, new_mesh_long_term_key)):
                message = pckt.encrypt(self.session_key, value.encode())
                message.insert(0, prefix)
                await self._write(PAIR_CHAR_UUID, bytes(message))
            await asyncio.sleep(1)
            async with asyncio.timeout(GATT_TIMEOUT):
                reply = bytearray(await self.client.read_gatt_char(PAIR_CHAR_UUID))
        if reply[0] == 0x7:
            self.mesh_name = new_mesh_name
            self.mesh_password = new_mesh_password
            logger.info('[%s][%s] Mesh network settings accepted', self.mesh_name, self.mac)
            return True
        logger.warning('[%s][%s] Mesh network settings change failed: %s', self.mesh_name, self.mac, bytes(reply).hex())
        return False

    async def _read(self, uuid):
        async with self._lock:
            if not self.is_connected:
                raise ConnectionError(f'{self.mac} is not connected')
            async with asyncio.timeout(GATT_TIMEOUT):
                return await self.client.read_gatt_char(uuid)

    async def getFirmwareRevision(self):
        """
        Returns :
            The firmware version as a null terminated utf-8 string.
        """
        return await self._read(FIRMWARE_REV_UUID)

    async def getHardwareRevision(self):
        """
        Returns :
            The hardware version as a null terminated utf-8 string.
        """
        return await self._read(HARDWARE_REV_UUID)

    async def getModelNumber(self):
        """
        Returns :
            The model as a null terminated utf-8 string.
        """
        return await self._read(MODEL_NBR_UUID)
