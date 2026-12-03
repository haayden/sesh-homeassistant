"""Stay connected: Home Assistant keeps a Dr. Dabber Switch, and takes it back when it wakes.

On, the buttons work with no Sesh panel open. Off, the rig is let go when the panel closes, so a
phone can have it (a rig takes one connection).
"""
from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import SeshConfigEntry
from .const import DOMAIN
from .sensor import account_device

OWNED = f"{DOMAIN}_stay_switch"


async def async_setup_entry(hass: HomeAssistant, entry: SeshConfigEntry, add: AddEntitiesCallback) -> None:
    from . import ble

    bridge = hass.data.get(ble.DATA) if ble else None
    if bridge is None or hass.data.get(OWNED):
        return
    await bridge.switch_rigs()  # loads the saved choice
    hass.data[OWNED] = entry.entry_id
    entry.async_on_unload(lambda: hass.data.pop(OWNED, None))
    add([StaySwitch(bridge, entry)])


class StaySwitch(SwitchEntity):
    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "stay_connected"
    _attr_icon = "mdi:bluetooth-connect"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_unique_id = f"{DOMAIN}_stay_connected"

    def __init__(self, bridge, entry: SeshConfigEntry) -> None:
        self.bridge = bridge
        self._attr_device_info = account_device(entry.runtime_data)

    @property
    def is_on(self) -> bool:
        return self.bridge.stay

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.bridge.set_stay(True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.bridge.set_stay(False)
        self.async_write_ha_state()
