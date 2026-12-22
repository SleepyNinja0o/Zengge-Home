"""Test fixtures: a fake Bluetooth stack for the Zengge integration."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from bleak.exc import BleakError

pytest_plugins = "pytest_homeassistant_custom_component"

MAC1 = "AA:BB:CC:DD:EE:01"
MAC2 = "AA:BB:CC:DD:EE:02"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


class FakeClient:
    """Stands in for a connected BleakClient."""

    def __init__(self, env: "Env", mac: str, disconnected_callback):
        self.env = env
        self.mac = mac
        self.dcb = disconnected_callback
        self.is_connected = True
        self.writes: list[tuple[str, bytes]] = []
        self.notify = None
        self.disconnect_calls = 0
        self.hang = False
        self.fail = False
        if env.esphome:
            self._backend = FakeProxyBackend(self)
            self.services = SimpleNamespace(get_characteristic=lambda uuid: SimpleNamespace(handle=17))

    async def write_gatt_char(self, uuid, data, response=None):
        if self.hang:
            await asyncio.sleep(3600)
        if self.fail:
            raise BleakError("write failed")
        self.writes.append((uuid, bytes(data)))

    async def read_gatt_char(self, uuid):
        return bytes([self.env.login_reply.get(self.mac, 0x0D)]) + bytes(range(1, 9))

    async def start_notify(self, uuid, callback):
        if self.env.esphome:
            # What bleak-esphome raises for Telink lights (they have no CCCD)
            raise BleakError(f"proxy: {self.mac}: Characteristic {uuid} "
                             "does not have a characteristic client config descriptor.")
        self.notify = callback

    async def disconnect(self):
        self.disconnect_calls += 1
        was_connected, self.is_connected = self.is_connected, False
        if was_connected and self.dcb:
            self.dcb(self)  # real bleak also calls back on a requested disconnect

    def drop(self):
        """Simulate the link dropping on its own."""
        self.is_connected = False
        self.dcb(self)


class FakeProxyBackend:
    """Stands in for bleak-esphome's client behind an ESPHome Bluetooth proxy."""

    def __init__(self, client: FakeClient):
        self._address_as_int = 1
        self._notify_cancels = {}

        async def bluetooth_gatt_start_notify(address, handle, callback, timeout):
            client.notify = lambda _char, data: callback(handle, data)
            return lambda: None

        self._client = SimpleNamespace(bluetooth_gatt_start_notify=bluetooth_gatt_start_notify)


@dataclass
class Env:
    #: address -> RSSI of advertising lights
    seen: dict[str, int] = field(default_factory=lambda: {MAC1: -50, MAC2: -70})
    unreachable: set[str] = field(default_factory=set)
    login_reply: dict[str, int] = field(default_factory=dict)
    clients: list[FakeClient] = field(default_factory=list)
    connect_delay: float = 0
    #: connect through a (fake) ESPHome Bluetooth proxy
    esphome: bool = False

    def connected(self) -> list[FakeClient]:
        return [c for c in self.clients if c.is_connected]


@pytest.fixture
def env():
    env = Env()

    async def fake_establish(client_class, device, name, disconnected_callback=None, **kwargs):
        if env.connect_delay:
            await asyncio.sleep(env.connect_delay)
        if name in env.unreachable:
            raise BleakError(f"{name} unreachable")
        client = FakeClient(env, name, disconnected_callback)
        env.clients.append(client)
        return client

    def discovered(hass, connectable=True):
        return [SimpleNamespace(address=mac, rssi=rssi) for mac, rssi in env.seen.items()]

    def ble_device(hass, address, connectable=True):
        return SimpleNamespace(address=address) if address in env.seen else None

    with (
        patch("custom_components.zenggemesh.zenggemeshlight.establish_connection", fake_establish),
        patch("homeassistant.components.bluetooth.async_discovered_service_info", discovered),
        patch("homeassistant.components.bluetooth.async_ble_device_from_address", ble_device),
        patch("custom_components.zenggemesh.zengge_mesh.STATUS_SETTLE_TIME", 0.01),
    ):
        yield env
