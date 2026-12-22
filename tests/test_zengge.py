"""Behaviour tests for the Zengge mesh integration against real Home Assistant."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant import config_entries
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.zenggemesh.const import DOMAIN
from custom_components.zenggemesh.zenggemeshlight import COMMAND_CHAR_UUID
from custom_components.zenggemesh.zenggemeshlight import packetutils as pk

from .conftest import MAC1, MAC2

DEVICES = [
    {"mesh_id": 1, "name": "Lamp 1", "mac": MAC1.lower(), "model": "Spot_1", "manufacturer": "Zengge",
     "firmware": "1.0", "hardware": None, "type": "light|color|temperature|dimming"},
    {"mesh_id": 2, "name": "Lamp 2", "mac": MAC2, "model": "Bulb", "manufacturer": "Zengge",
     "firmware": "1.0", "hardware": None, "type": "light|color|temperature|dimming"},
]
DATA = {"mesh_name": "meshname", "mesh_password": "meshpass", "mesh_key": "ltk", "devices": DEVICES}
L1, L2 = "light.lamp_1", "light.lamp_2"


async def setup(hass: HomeAssistant, data=DATA) -> MockConfigEntry:
    hass.config.components.update({"bluetooth", "bluetooth_adapters"})
    entry = MockConfigEntry(domain=DOMAIN, data=data, unique_id="meshname")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry


def mesh_of(entry):
    return entry.runtime_data


def notify(hass, entry, *devices):
    """Push an encrypted status notification (up to 2 devices) through the live connection."""
    light = mesh_of(entry)._connected_bluetooth_device
    plain = bytearray([0xDC, 0, 0])
    for i in range(2):
        plain += bytes(devices[i]) if i < len(devices) else bytes(5)
    plain = bytes(plain.ljust(13, b"\0"))
    header = bytes([1, 2, 3, 4, 5])
    addr = bytearray.fromhex(light.mac.replace(":", ""))
    addr.reverse()
    nonce = bytes(addr[0:3] + header)
    check = pk.make_checksum(light.session_key, nonce, plain)
    packet = header + bytes(check[0:2]) + bytes(pk.crypt_payload(light.session_key, nonce, plain))
    light.client.notify(None, bytearray(packet))


def commands(client, key):
    """Decode command packets written by the integration -> [(dest, opcode, data)]."""
    out = []
    addr = bytearray.fromhex(client.mac.replace(":", ""))
    addr.reverse()
    for uuid, packet in client.writes:
        if uuid != COMMAND_CHAR_UUID:
            continue
        nonce = bytes(addr[0:4] + b"\x01" + packet[0:3])
        payload = pk.crypt_payload(key, nonce, packet[5:])
        out.append((payload[0] | payload[1] << 8, payload[2], bytes(payload[5:])))
    return out


def errors(caplog):
    return [r for r in caplog.records if r.levelno >= logging.ERROR]


async def call(hass, service, entity_id, **data):
    await hass.services.async_call("light", service, {"entity_id": entity_id, **data}, blocking=True)


async def test_setup_status_and_devices(hass, env, caplog):
    entry = await setup(hass)
    mesh = mesh_of(entry)

    # Connected to the strongest light; one connection only.
    assert [c.mac for c in env.connected()] == [MAC1]
    assert hass.states.get("sensor.zengge_mesh").state == "Lamp 1"
    # No status yet -> unavailable.
    assert hass.states.get(L1).state == STATE_UNAVAILABLE

    notify(hass, entry, (1, 1, 40, 0, 20), (2, 1, 0, 0, 0))
    await hass.async_block_till_done()
    s1, s2 = hass.states.get(L1), hass.states.get(L2)
    assert s1.state == STATE_ON
    assert s1.attributes["color_mode"] == "color_temp"
    assert s1.attributes["brightness"] == 102
    assert s1.attributes["supported_color_modes"] == ["color_temp", "rgb"]
    assert s1.attributes["color_temp_kelvin"] == 5740  # 20% of the way from 6500K to 2700K
    assert s1.attributes["icon"] == "mdi:wall-sconce-flat"
    assert s2.state == STATE_OFF

    notify(hass, entry, (2, 1, 50, 63, 0))  # RGB mode, hue 0 = red
    await hass.async_block_till_done()
    s2 = hass.states.get(L2)
    assert s2.state == STATE_ON and s2.attributes["color_mode"] == "rgb"
    assert s2.attributes["rgb_color"] == (255, 0, 0)

    # Lights hang off the mesh hub device via via_device_id.
    reg = dr.async_get(hass)
    by_id = {i: d for d in dr.async_entries_for_config_entry(reg, entry.entry_id) for i in d.identifiers}
    hub, lamp = by_id.get((DOMAIN, mesh.identifier)), by_id.get((DOMAIN, "zenggemesh-1"))
    assert hub and lamp and lamp.via_device_id == hub.id
    assert "via_device" not in caplog.text and "CONN_CLASS" not in caplog.text
    assert not errors(caplog), caplog.text


async def test_esphome_proxy_without_cccd(hass, env, caplog):
    """ESPHome proxies refuse start_notify on Telink lights; status must still arrive."""
    env.esphome = True
    entry = await setup(hass)
    assert [c.mac for c in env.connected()] == [MAC1]
    assert 17 in env.clients[0]._backend._notify_cancels

    notify(hass, entry, (1, 1, 40, 0, 20))
    await hass.async_block_till_done()
    assert hass.states.get(L1).state == STATE_ON
    assert not errors(caplog), caplog.text


async def test_unknown_placeholders_hidden(hass, env):
    """Entries made by older versions stored 'unknown' for missing cloud fields."""
    device = {**DEVICES[0], "model": "unknown", "manufacturer": "unknown", "firmware": "unknown"}
    entry = await setup(hass, {**DATA, "devices": [device]})
    reg = dr.async_get(hass)
    lamp = next(d for d in dr.async_entries_for_config_entry(reg, entry.entry_id)
                if (DOMAIN, "zenggemesh-1") in d.identifiers)
    assert (lamp.model, lamp.manufacturer, lamp.sw_version) == (None, "Zengge", None)


async def test_commands(hass, env, caplog):
    entry = await setup(hass)
    notify(hass, entry, (1, 1, 100, 0, 0))
    await hass.async_block_till_done()
    client = env.connected()[0]
    key = mesh_of(entry)._connected_bluetooth_device.session_key

    await call(hass, "turn_on", L1, color_temp_kelvin=2700, brightness=255)
    await call(hass, "turn_on", L1, rgb_color=(0, 255, 0))
    await call(hass, "turn_on", L1, brightness=128)
    await call(hass, "turn_off", L1)
    await call(hass, "turn_on", L1)
    assert commands(client, key) == [
        (1, 0xE2, bytes([0xFF, 0x62, 100, 100, 0, 0, 0, 0, 0, 0])),
        (1, 0xE2, bytes([0xFF, 0x60, 0, 255, 0, 0, 0, 0, 0, 0])),
        (1, 0xD0, bytes([0xFF, 0x02, 51, 0x06, 0, 0, 0, 0, 0, 0])),
        (1, 0xD0, bytes([0xFF, 0x01, 0, 0, 0, 0, 0, 0, 0, 0])),
        (1, 0xD0, bytes([0xFF, 0x01, 1, 0, 0, 0, 0, 0, 0, 0])),
    ]
    s = hass.states.get(L1)
    assert s.state == STATE_ON and s.attributes["color_mode"] == "rgb" and s.attributes["brightness"] == 128
    assert not errors(caplog), caplog.text


async def test_hung_write_recovers(hass, env, caplog):
    """A write that never completes must not wedge the integration (old stuck-flag bug)."""
    entry = await setup(hass)
    mesh = mesh_of(entry)
    notify(hass, entry, (1, 1, 100, 0, 0))
    await hass.async_block_till_done()
    first = env.connected()[0]
    first.hang = True

    with patch("custom_components.zenggemesh.zenggemeshlight.GATT_TIMEOUT", 0.2):
        start = time.monotonic()
        await mesh.async_refresh()
        assert time.monotonic() - start < 3
    # The poll dropped the hung link and reconnected in the same run.
    assert mesh.last_update_success
    assert first.disconnect_calls == 1 and not first.is_connected
    assert len(env.clients) == 2 and env.clients[1].is_connected
    assert hass.states.get(L1).state == STATE_UNAVAILABLE  # until the light reports again

    notify(hass, entry, (1, 1, 100, 0, 0))
    await hass.async_block_till_done()
    await call(hass, "turn_off", L1)
    key = mesh._connected_bluetooth_device.session_key
    assert commands(env.clients[1], key) == [(1, 0xD0, bytes([0xFF, 0x01, 0] + [0] * 7))]
    assert hass.states.get(L1).state == STATE_OFF


async def test_failed_write_retries_on_new_connection(hass, env):
    entry = await setup(hass)
    notify(hass, entry, (1, 1, 100, 0, 0))
    await hass.async_block_till_done()
    env.connected()[0].fail = True
    await call(hass, "turn_off", L1)
    assert len(env.clients) == 2 and env.clients[0].disconnect_calls == 1
    key = mesh_of(entry)._connected_bluetooth_device.session_key
    assert len(commands(env.clients[1], key)) == 1


async def test_rejected_login_tries_next_light(hass, env):
    env.login_reply[MAC1] = 0x0E
    entry = await setup(hass)
    assert [c.mac for c in env.connected()] == [MAC2]
    assert env.clients[0].mac == MAC1 and env.clients[0].disconnect_calls == 1
    assert mesh_of(entry).state["connected_device"] == "Lamp 2"


async def test_drop_reconnects_immediately_and_stale_callbacks_ignored(hass, env):
    entry = await setup(hass)
    notify(hass, entry, (1, 1, 100, 0, 0))
    await hass.async_block_till_done()
    old = env.connected()[0]
    old.drop()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(L1).state == STATE_UNAVAILABLE
    assert len(env.connected()) == 1 and env.connected()[0] is not old  # reconnected without waiting a poll

    # A late callback from the old client must not disturb the new connection.
    notify(hass, entry, (1, 1, 100, 0, 0))
    await hass.async_block_till_done()
    old.dcb(old)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(L1).state == STATE_ON
    assert len(env.clients) == 2


async def test_no_light_in_range(hass, env, caplog):
    env.seen.clear()
    entry = await setup(hass)
    assert not env.clients and not mesh_of(entry).last_update_success
    # (Home Assistant skips service calls to unavailable lights, so call the mesh directly.)
    with pytest.raises(HomeAssistantError, match="Could not connect"):
        await mesh_of(entry).async_on(1)
    # Before HA has UpdateFailedUnreachable, the coordinator logs one error per outage.
    assert all("Could not connect" in r.getMessage() for r in errors(caplog)), caplog.text


async def test_concurrent_commands_share_one_connection(hass, env):
    entry = await setup(hass)
    notify(hass, entry, (1, 1, 100, 0, 0), (2, 1, 100, 0, 0))
    await hass.async_block_till_done()
    await mesh_of(entry)._disconnect_current_device()
    env.connect_delay = 0.2
    await asyncio.gather(*(call(hass, "turn_on", e) for e in (L1, L2, L1)))
    assert len(env.connected()) == 1 and len(env.clients) == 2


async def test_stale_light_goes_unavailable(hass, env):
    entry = await setup(hass)
    notify(hass, entry, (1, 1, 100, 0, 0), (2, 1, 100, 0, 0))
    await hass.async_block_till_done()
    mesh = mesh_of(entry)
    mesh._devices[2]["last_update"] = dt_util.now() - timedelta(seconds=120)
    await mesh.async_refresh()
    assert hass.states.get(L1).state == STATE_ON
    assert hass.states.get(L2).state == STATE_UNAVAILABLE


async def test_unload_disconnects_and_stops(hass, env):
    entry = await setup(hass)
    client = env.connected()[0]
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert client.disconnect_calls == 1 and not env.connected()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=5))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(env.clients) == 1  # no reconnect after unload


class FakeCloud:
    countries: list = []

    def __init__(self, username, password, country):
        FakeCloud.countries.append(country)

    def devices(self):
        return [
            {"deviceType": 65, "meshAddress": 1, "macAddress": MAC1, "displayName": "Lamp 1"},
            {"deviceType": 65, "meshAddress": 2, "macAddress": None, "displayName": "No MAC"},
        ]

    def credentials(self):
        return {"meshKey": "meshname", "meshPassword": "meshpass", "meshLTK": "ltk"}


async def test_config_flow(hass, env):
    with (
        patch("custom_components.zenggemesh.config_flow.ZenggeConnect", FakeCloud),
        patch("custom_components.zenggemesh.async_setup_entry", return_value=True),
    ):
        for expected in (FlowResultType.CREATE_ENTRY, FlowResultType.ABORT):
            result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
            assert result["step_id"] == "import_select"
            result = await hass.config_entries.flow.async_configure(result["flow_id"], {"type": "Zengge Cloud"})
            assert result["step_id"] == "zengge_connect"
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], {"username": "u@example.com", "password": "pw", "country": "DE"})
            assert result["type"] is expected
        assert result["reason"] == "already_configured"
    assert FakeCloud.countries == ["DE", "DE"]  # the chosen country reaches the cloud client
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert [d["mac"] for d in entry.data["devices"]] == [MAC1]
    assert entry.data["devices"][0]["model"] is None  # not the text "unknown"
    assert entry.unique_id == "meshname"


def test_country_server():
    from custom_components.zenggemesh.zengge_connect import get_country_server

    assert get_country_server("DE") == "eumeshcloud.magichue.net:8081/MeshClouds/"
    assert get_country_server("JP") == "dymeshcloud.magichue.net:8081/MeshClouds/"
    assert get_country_server("US") == get_country_server("XX") == get_country_server(None) \
        == "usmeshcloud.magichue.net:8081/MeshClouds/"
