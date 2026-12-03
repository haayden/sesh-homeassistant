"""Start dab and Stop dab for each Dr. Dabber Switch that Home Assistant's Bluetooth knows.

They work with no Sesh panel open, as long as Home Assistant holds the rig ("Stay connected").
A press heats the rig on the profile it is on, so only press it with the rig in front of you.
"""
from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import SeshConfigEntry
from .const import DOMAIN

OWNED = f"{DOMAIN}_rig_buttons"


async def async_setup_entry(hass: HomeAssistant, entry: SeshConfigEntry, add: AddEntitiesCallback) -> None:
    from . import ble

    bridge = hass.data.get(ble.DATA) if ble else None
    if bridge is None:
        return
    # The rigs belong to Home Assistant, not to one Sesh account: one set of buttons however many are set up.
    owned: set[str] = hass.data.setdefault(OWNED, set())
    mine: set[str] = set()
    rigs = await bridge.switch_rigs()

    @callback
    def add_rig(address: str) -> None:
        if address in owned:
            return
        owned.add(address)
        mine.add(address)
        add([RigButton(bridge, address, rigs.get(address), "start_dab", True), RigButton(bridge, address, rigs.get(address), "stop_dab", False)])

    for address in rigs:
        add_rig(address)
    entry.async_on_unload(async_dispatcher_connect(hass, ble.SIGNAL_RIG, add_rig))
    entry.async_on_unload(lambda: owned.difference_update(mine))


def rig_device(address: str, name: str | None) -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, address)},
        connections={(CONNECTION_BLUETOOTH, address)},
        name=name or "Switch",
        manufacturer="Dr. Dabber",
    )


class RigButton(ButtonEntity):
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, bridge, address: str, name: str | None, key: str, heat: bool) -> None:
        self.bridge = bridge
        self.address = address
        self.heat = heat
        self._attr_translation_key = key
        self._attr_icon = "mdi:fire" if heat else "mdi:fire-off"
        self._attr_unique_id = f"{address}_{key}"
        self._attr_device_info = rig_device(address, name)

    @property
    def available(self) -> bool:
        return self.bridge.connected(self.address)

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self.bridge.listen(self.async_write_ha_state))

    async def async_press(self) -> None:
        from .ble import BleError

        try:
            await self.bridge.session(self.address, self.heat)
        except BleError as e:
            raise HomeAssistantError(str(e)) from e
