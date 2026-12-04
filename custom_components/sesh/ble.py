"""Rigs over Home Assistant's Bluetooth, for the app in the sidebar.

The Sesh page asks for rigs through navigator.bluetooth. Inside the panel that is the same stand-in
the phone and PC apps use (ios/Web/polyfill.js in the Sesh repo): every call becomes a small
command (pick a device, connect, list services, read, write, notify) that sesh-panel.js sends to
the websocket commands below. Home Assistant's own adapter or an ESPHome Bluetooth proxy does the
radio work, so the rig only has to be near one of those, not near the browser.

A rig takes one connection, so every open panel shares it. When the last panel closes, the rig is
let go after a short wait (long enough for a page reload) so a phone can have it again.

A Dr. Dabber Switch is the exception while "Stay connected" is on (the default): Home Assistant
keeps it, and takes it back whenever it wakes, so the Start dab and Stop dab buttons work with
no panel open. Home Assistant only reports an advertisement that changed, and a Switch that drops
and comes back says the same thing as before, so a kept Switch is also looked for on a timer. Frames: part B of docs/PROTOCOL.md in the Sesh repo.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable

import bleak_retry_connector
import voluptuous as vol
from bleak import BleakClient
from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.backends.service import BleakGATTService
from bleak.exc import BleakError

from homeassistant.components import bluetooth, websocket_api
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.storage import Store

from .const import DOMAIN

_LOG = logging.getLogger(__name__)

# Long enough for the panel's page to reload and pick its rig back up.
RELEASE_AFTER_S = 20
# Errors a rig gives when it wants an encrypted link first (the Peak's PUP read, A2.2 in the
# Sesh repo's docs/PROTOCOL.md).
WANTS_PAIRING = re.compile(r"auth|encrypt|insufficient", re.I)
# Bleak's property names, as Web Bluetooth spells them.
PROPERTIES = {
    "broadcast": "broadcast",
    "read": "read",
    "writeWithoutResponse": "write-without-response",
    "write": "write",
    "notify": "notify",
    "indicate": "indicate",
    "authenticatedSignedWrites": "authenticated-signed-writes",
    "reliableWrite": "reliable-write",
    "writableAuxiliaries": "writable-auxiliaries",
}
# A Switch's control service -> (write, notify). Switch 2, then Switch GO: same frames on both.
SWITCHES = {
    "0000fee7-0000-1000-8000-00805f9b34fb": ("0000fec1-0000-1000-8000-00805f9b34fb", "0000fec2-0000-1000-8000-00805f9b34fb"),
    "55535343-fe7d-4ae5-8fa9-9fafd205e455": ("49535343-8841-43f4-a8d4-ecbe34729bb3", "49535343-1e4d-4bd9-ba61-23c647249616"),
}
STATUS, SETTINGS, CLOCK, ON = 0xA9, 0xB9, 0xB1, 0xAA
# The settings frame rewrites everything, so it is only built from a status this fresh.
STALE_S = 30
# How often a kept Switch that isn't connected is looked for, and how lately it has to have been heard.
RETAKE_EVERY_S = 15
HEARD_WITHIN_S = 30
DATA = f"{DOMAIN}_ble"
SIGNAL_RIG = f"{DOMAIN}_switch_rig"
COMMANDS = ("scan", "getDevices", "connect", "disconnect", "forget", "services", "characteristics", "read", "write", "notify")


class BleError(Exception):
    """Fails one call. `name` is the DOMException the page sees, like a browser would throw."""

    def __init__(self, name: str, message: str) -> None:
        super().__init__(message)
        self.name = name


@dataclass
class Link:
    client: BleakClient
    notifying: set[str] = field(default_factory=set)
    paired: bool = False
    # A Switch: (service, write, notify), and the last status frame it pushed.
    control: tuple[str, str, str] | None = None
    status: bytes | None = None
    status_at: float = 0.0


def is_status(data: bytes) -> bool:
    return len(data) >= 19 and data[0] == STATUS and 1 <= data[3] <= 5 and data[12] in (0x0F, 0x0C)


def settings_frame(status: bytes, heat: bool) -> bytes:
    """The full-state frame from the rig's own last status, with only the heater changed."""
    f = bytearray(20)
    f[0] = f[19] = SETTINGS
    f[1] = 20
    f[3] = status[3]  # preset
    f[6] = status[6]  # light mode
    f[8] = min(60, max(1, status[8] or 10))  # auto shut-off, minutes
    f[9] = status[12]  # unit
    f[10] = ON if heat else 0
    f[11] = status[14]  # haptic
    f[12] = 0 if heat else min(9, status[15])  # +10 s steps: a new dab starts from none
    f[13] = min(100, status[18])  # brightness
    return bytes(f)


def matches(f: dict, info: bluetooth.BluetoothServiceInfoBleak) -> bool:
    """One Web Bluetooth scan filter: every part it names has to match."""
    advertised = {u.lower() for u in info.service_uuids}
    if not set(f.get("services") or []) <= advertised:
        return False
    if f.get("name") is not None and info.name != f["name"]:
        return False
    if f.get("namePrefix") and not (info.name or "").startswith(f["namePrefix"]):
        return False
    return all(m.get("companyIdentifier") in info.manufacturer_data for m in f.get("manufacturerData") or [])


def shown_name(info: bluetooth.BluetoothServiceInfoBleak) -> str | None:
    # Home Assistant fills in the address when a device advertises no name.
    name = info.name
    if not name or name.replace("-", ":").upper() == info.address.upper():
        return None
    return name


class Bridge:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.links: dict[str, Link] = {}
        self._subs: set[Callable[[dict], None]] = set()
        self._release: CALLBACK_TYPE | None = None
        self._store: Store[dict] = Store(hass, 1, f"{DOMAIN}.rigs")
        self._rigs: dict[str, str | None] | None = None
        self._switches: set[str] = set()
        self.stay = True
        self._watching: dict[str, CALLBACK_TYPE] = {}
        self._retaking: CALLBACK_TYPE | None = None
        self._busy: set[str] = set()
        # Rigs the page let go: not taken back while a panel is open, unless it connects them again.
        self._paused: set[str] = set()
        self._listeners: set[Callable[[], None]] = set()

    # ---- events to every open panel --------------------------------------------------------

    @callback
    def subscribe(self, send: Callable[[dict], None]) -> CALLBACK_TYPE:
        self._subs.add(send)
        self._cancel_release()

        @callback
        def unsubscribe() -> None:
            self._subs.discard(send)
            if not self._subs:
                # The page also hangs up after its own failed reconnect: that only holds while it is open.
                self._paused.clear()
                self._schedule_release()

        return unsubscribe

    @callback
    def _emit(self, event: dict) -> None:
        for send in list(self._subs):
            send(event)

    @callback
    def _schedule_release(self) -> None:
        self._cancel_release()
        # Only for a rig that would be let go: a kept Switch needs no timer.
        if any(not (self.stay and link.control) for link in self.links.values()):
            self._release = async_call_later(self.hass, RELEASE_AFTER_S, self._let_go)

    @callback
    def _cancel_release(self) -> None:
        if self._release:
            self._release()
            self._release = None

    async def _let_go(self, _now: Any) -> None:
        self._release = None
        if self._subs:
            return
        for address, link in list(self.links.items()):
            if self.stay and link.control:
                continue
            _LOG.debug("No Sesh panel open: letting %s go", address)
            await self._disconnect(address)

    # ---- commands -----------------------------------------------------------------------------

    async def call(self, msg: dict) -> Any:
        if "bluetooth" not in self.hass.config.components:
            raise BleError("NotSupportedError", "Home Assistant's Bluetooth isn't set up.")
        cmd = msg["cmd"]
        if cmd == "scan":
            return self._scan(msg.get("filters") or [], msg.get("acceptAllDevices", False))
        if cmd == "getDevices":
            return [{"id": a, "name": n} for a, n in (await self._remembered()).items()]
        if cmd == "connect":
            self._paused.discard(msg["device"])
            return await self._connect(msg["device"])
        if cmd == "disconnect":
            self._paused.add(msg["device"])
            return await self._disconnect(msg["device"])
        if cmd == "forget":
            await self._disconnect(msg["device"])
            rigs = await self._remembered()
            self._unwatch(msg["device"])
            if msg["device"] in rigs or msg["device"] in self._switches:
                rigs.pop(msg["device"], None)
                self._switches.discard(msg["device"])
                await self._save()
            return None
        if cmd == "services":
            return self._services(msg["device"], msg.get("service"))
        if cmd == "characteristics":
            return [
                {"uuid": c.uuid, "properties": {k: v in c.properties for k, v in PROPERTIES.items()}}
                for c in self._characteristics(msg["device"], msg["service"], msg.get("characteristic"))
            ]
        if cmd == "read":
            return await self._read(msg)
        if cmd == "write":
            return await self._write(msg)
        if cmd == "notify":
            return await self._notify(msg)
        raise BleError("NotSupportedError", f"Unknown command {cmd}.")

    @callback
    def _scan(self, filters: list[dict], accept_all: bool) -> dict:
        found: dict[str, dict] = {}
        for info in bluetooth.async_discovered_service_info(self.hass, connectable=True):
            if not accept_all and not any(matches(f, info) for f in filters):
                continue
            scanner = bluetooth.async_scanner_by_source(self.hass, info.source)
            found[info.address] = {
                "id": info.address,
                "name": shown_name(info),
                "rssi": info.rssi,
                "via": scanner.name if scanner else None,
            }
        devices = sorted(found.values(), key=lambda d: -(d["rssi"] if d["rssi"] is not None else -127))
        return {"devices": devices, "scanners": bluetooth.async_scanner_count(self.hass, connectable=True)}

    async def _remembered(self) -> dict[str, str | None]:
        if self._rigs is None:
            saved = (await self._store.async_load()) or {}
            self._rigs = dict(saved.get("rigs", {}))
            self._switches = set(saved.get("switches", []))
            self.stay = saved.get("stay", True)
        return self._rigs

    async def _save(self) -> None:
        await self._store.async_save({"rigs": self._rigs or {}, "switches": sorted(self._switches), "stay": self.stay})

    async def _connect(self, address: str) -> None:
        link = self.links.get(address)
        if link and link.client.is_connected:
            return None
        self.links.pop(address, None)
        device = bluetooth.async_ble_device_from_address(self.hass, address, connectable=True)
        if device is None:
            raise BleError("NetworkError", "Home Assistant can't hear that rig. Wake it, and keep it near a Bluetooth adapter or proxy.")
        info = bluetooth.async_last_service_info(self.hass, address, connectable=True)
        name = shown_name(info) if info else None

        @callback
        def dropped(client: BleakClient) -> None:
            link = self.links.get(address)
            if link is None or link.client is not client:
                return
            del self.links[address]
            self._emit({"type": "disconnected", "device": address})
            self._changed()

        try:
            # Looked up now, not at import: Home Assistant swaps in its proxy-aware client when its
            # Bluetooth starts, and that may be after this file loaded.
            client = await bleak_retry_connector.establish_connection(
                bleak_retry_connector.BleakClientWithServiceCache, device, name or address, disconnected_callback=dropped, max_attempts=3
            )
        except (BleakError, TimeoutError) as e:
            raise BleError("NetworkError", f"Couldn't connect through Home Assistant: {e}") from e
        link = self.links[address] = Link(client)
        rigs = await self._remembered()
        new_switch = False
        for service, (write, notify) in SWITCHES.items():
            if any(s.uuid == service for s in client.services):
                link.control = (service, write, notify)
                new_switch = address not in self._switches
                self._switches.add(address)
                break
        if new_switch or address not in rigs or (name and rigs[address] != name):
            rigs[address] = name or rigs.get(address)
            await self._save()
        if new_switch:
            async_dispatcher_send(self.hass, SIGNAL_RIG, address)
        if self.stay and link.control:
            self._watch(address)
            await self._listen(address)
        if not self._subs:
            self._schedule_release()
        self._changed()
        return None

    async def _disconnect(self, address: str) -> None:
        link = self.links.pop(address, None)
        if link is None:
            return None
        try:
            await link.client.disconnect()
        except BleakError as e:
            _LOG.debug("Disconnecting %s: %s", address, e)
        self._emit({"type": "disconnected", "device": address})
        self._changed()
        return None

    # ---- a Switch kept without a panel -------------------------------------------------------

    async def start(self) -> None:
        """At startup: wait for the remembered Switches to show up."""
        await self._remembered()
        if self.stay and "bluetooth" in self.hass.config.components:
            for address in self._switches:
                self._watch(address)

    async def switch_rigs(self) -> dict[str, str | None]:
        rigs = await self._remembered()
        return {a: rigs.get(a) for a in sorted(self._switches)}

    @callback
    def listen(self, changed: Callable[[], None]) -> CALLBACK_TYPE:
        """Entities: called when a rig connects, drops, or starts or stops heating."""
        self._listeners.add(changed)
        return lambda: self._listeners.discard(changed)

    @callback
    def _changed(self) -> None:
        for changed in list(self._listeners):
            changed()

    def connected(self, address: str) -> bool:
        link = self.links.get(address)
        return bool(link and link.control and link.client.is_connected)

    def heating(self, address: str) -> bool:
        link = self.links.get(address)
        return bool(link and link.status and link.status[7] == ON and time.monotonic() - link.status_at <= STALE_S)

    async def set_stay(self, on: bool) -> None:
        await self._remembered()
        self.stay = on
        await self._save()
        if on:
            self._paused.clear()
            self._cancel_release()
            if not self._subs:
                self._schedule_release()
            for address in self._switches:
                self._watch(address)
                if self.connected(address):
                    await self._listen(address)
        else:
            for address in list(self._watching):
                self._unwatch(address)
            if not self._subs:
                self._schedule_release()
        self._changed()

    @callback
    def _watch(self, address: str) -> None:
        if address in self._watching or "bluetooth" not in self.hass.config.components:
            return

        @callback
        def heard(_info: Any, _change: Any) -> None:
            # A Switch only advertises when it is awake and nobody holds it.
            self._want(address)

        self._watching[address] = bluetooth.async_register_callback(
            self.hass, heard, {"address": address, "connectable": True}, bluetooth.BluetoothScanningMode.ACTIVE
        )
        if self._retaking is None:
            self._retaking = async_track_time_interval(self.hass, self._retake, timedelta(seconds=RETAKE_EVERY_S))
            self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._stop_retaking)

    @callback
    def _unwatch(self, address: str) -> None:
        if stop := self._watching.pop(address, None):
            stop()
        if not self._watching:
            self._stop_retaking()

    @callback
    def _stop_retaking(self, _event: Any = None) -> None:
        if self._retaking:
            self._retaking()
            self._retaking = None

    @callback
    def _want(self, address: str) -> None:
        if self.stay and address not in self.links and address not in self._busy and address not in self._paused:
            self._busy.add(address)
            self.hass.async_create_task(self._take(address), f"sesh take {address}")

    @callback
    def _retake(self, _now: Any) -> None:
        """The callback above misses a Switch whose advertisement didn't change, and a take that failed."""
        for address in list(self._watching):
            if address in self.links:
                continue
            info = bluetooth.async_last_service_info(self.hass, address, connectable=True)
            if info is not None and time.monotonic() - info.time <= HEARD_WITHIN_S:
                self._want(address)

    async def _take(self, address: str) -> None:
        try:
            await self._connect(address)
            link = self.links.get(address)
            if link and link.control:
                # The clock frame is the rig's "I'm here": the app sends it first too.
                now = datetime.now()
                await self._send(address, bytes([CLOCK, 9, now.year >> 8, now.year & 0xFF, now.month, now.day, now.hour, now.minute, CLOCK]))
        except BleError as e:
            _LOG.debug("Taking %s back: %s", address, e)
        finally:
            self._busy.discard(address)

    async def _listen(self, address: str) -> None:
        """Follow the rig's status ourselves, so it is there with no page open."""
        link = self.links[address]
        service, _write, notify = link.control
        try:
            await self._notify({"device": address, "service": service, "characteristic": notify, "on": True})
        except BleError as e:
            _LOG.debug("Following %s: %s", address, e)

    async def _send(self, address: str, frame: bytes) -> None:
        link = self._link(address)
        service, write, _notify = link.control
        char = self._characteristics(address, service, write)[0]
        await self._write(
            {"device": address, "service": service, "characteristic": write, "value": list(frame), "withResponse": "write" in char.properties}
        )

    async def session(self, address: str, heat: bool) -> None:
        """Start or stop a dab on the profile the rig is on."""
        link = self.links.get(address)
        if link is None or not link.control or not link.client.is_connected:
            raise BleError("NetworkError", "The rig isn't connected to Home Assistant. Wake it and try again.")
        if link.status is None or time.monotonic() - link.status_at > STALE_S:
            raise BleError("InvalidStateError", "No fresh status from the rig yet. Give it a second.")
        if heat == (link.status[7] == ON):
            return
        await self._send(address, settings_frame(link.status, heat))

    def _link(self, address: str) -> Link:
        link = self.links.get(address)
        if link is None or not link.client.is_connected:
            raise BleError("NetworkError", "GATT Server is disconnected.")
        return link

    def _services(self, address: str, want: str | None) -> list[str]:
        uuids = list(dict.fromkeys(s.uuid for s in self._link(address).client.services))
        if want is None:
            return uuids
        if want not in uuids:
            raise BleError("NotFoundError", f"No Services matching UUID {want} found in Device.")
        return [want]

    def _service(self, address: str, uuid: str) -> BleakGATTService:
        for s in self._link(address).client.services:
            if s.uuid == uuid:
                return s
        raise BleError("NotFoundError", "Service not found.")

    def _characteristics(self, address: str, service: str, want: str | None) -> list[BleakGATTCharacteristic]:
        first: dict[str, BleakGATTCharacteristic] = {}
        for c in self._service(address, service).characteristics:
            first.setdefault(c.uuid, c)
        chars = list(first.values())
        if want is None:
            return chars
        chars = [c for c in chars if c.uuid == want]
        if not chars:
            raise BleError("NotFoundError", f"No Characteristics matching UUID {want} found in Service.")
        return chars

    async def _gatt(self, msg: dict, what: str, op: Callable[[BleakClient, BleakGATTCharacteristic], Any]) -> Any:
        link = self._link(msg["device"])
        char = self._characteristics(msg["device"], msg["service"], msg["characteristic"])[0]
        try:
            try:
                return await op(link.client, char)
            except BleakError as e:
                # Pair once, the way the PC app does, then try again.
                if link.paired or not WANTS_PAIRING.search(str(e)):
                    raise
                link.paired = True
                _LOG.debug("%s on %s wants pairing: %s", what, msg["device"], e)
                await link.client.pair()
                return await op(link.client, char)
        except (BleakError, NotImplementedError, TimeoutError) as e:
            if not link.client.is_connected:
                raise BleError("NetworkError", "GATT Server is disconnected.") from e
            raise BleError("NotSupportedError", f"{what} failed: {e}") from e

    async def _read(self, msg: dict) -> list[int]:
        value = bytes(await self._gatt(msg, "Read", lambda client, c: client.read_gatt_char(c)))
        # A browser fires characteristicvaluechanged for reads too.
        self._emit({"type": "value", "key": f"{msg['device']}|{msg['service']}|{msg['characteristic']}", "value": list(value)})
        return list(value)

    async def _write(self, msg: dict) -> None:
        data = bytes(msg["value"])
        await self._gatt(msg, "Write", lambda client, c: client.write_gatt_char(c, data, response=msg.get("withResponse", True)))
        return None

    async def _notify(self, msg: dict) -> None:
        key = f"{msg['device']}|{msg['service']}|{msg['characteristic']}"
        link = self._link(msg["device"])
        if msg["on"] == (key in link.notifying):
            return None
        if not msg["on"] and self.stay and link.control and msg["characteristic"] == link.control[2]:
            return None  # the page is done with it, the buttons are not

        @callback
        def changed(_char: BleakGATTCharacteristic, data: bytearray) -> None:
            self._emit({"type": "value", "key": key, "value": list(data)})
            if link.control and is_status(data):
                was = link.status
                link.status, link.status_at = bytes(data), time.monotonic()
                if was is None or was[7] != data[7]:
                    self._changed()

        if msg["on"]:
            await self._gatt(msg, "Subscribing", lambda client, c: client.start_notify(c, changed))
            link.notifying.add(key)
        else:
            link.notifying.discard(key)
            await self._gatt(msg, "Unsubscribing", lambda client, c: client.stop_notify(c))
        return None


# ---- websocket commands (sesh-panel.js) --------------------------------------------------------


@callback
def async_setup(hass: HomeAssistant) -> Bridge:
    bridge = hass.data[DATA] = Bridge(hass)

    @websocket_api.websocket_command({vol.Required("type"): "sesh/ble/info"})
    @callback
    def info(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
        on = "bluetooth" in hass.config.components
        connection.send_result(msg["id"], {"available": on, "scanners": bluetooth.async_scanner_count(hass, connectable=True) if on else 0})

    @websocket_api.websocket_command(
        {
            vol.Required("type"): "sesh/ble",
            vol.Required("cmd"): vol.In(COMMANDS),
            vol.Optional("device"): str,
            vol.Optional("service"): vol.Any(str, None),
            vol.Optional("characteristic"): vol.Any(str, None),
            vol.Optional("value"): [vol.All(int, vol.Range(0, 255))],
            vol.Optional("withResponse"): bool,
            vol.Optional("on"): bool,
            vol.Optional("filters"): [dict],
            vol.Optional("acceptAllDevices"): bool,
        }
    )
    @websocket_api.async_response
    async def call(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
        try:
            result = await bridge.call(msg)
        except BleError as e:
            connection.send_error(msg["id"], e.name, str(e))
        except KeyError as e:
            connection.send_error(msg["id"], "TypeError", f"{msg['cmd']} needs {e.args[0]}.")
        else:
            connection.send_result(msg["id"], result)

    @websocket_api.websocket_command({vol.Required("type"): "sesh/ble/subscribe"})
    @callback
    def subscribe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
        connection.subscriptions[msg["id"]] = bridge.subscribe(
            lambda event: connection.send_message(websocket_api.event_message(msg["id"], event))
        )
        connection.send_result(msg["id"])

    for command in (info, call, subscribe):
        websocket_api.async_register_command(hass, command)
    return bridge
