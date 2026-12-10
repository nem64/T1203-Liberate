"""Relay switch for T1203-Liberate."""
from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchDeviceClass, SwitchEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import T1203LiberateConfigEntry
from .const import SIGNAL_NEW_DEVICE
from .entity import T1203LiberateEntity
from .hub import PlugState


async def async_setup_entry(
    hass: HomeAssistant, entry: T1203LiberateConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    hub = entry.runtime_data

    @callback
    def _new(plug: PlugState) -> None:
        async_add_entities([T1203LiberateSwitch(hub, plug)])

    entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_NEW_DEVICE, _new))
    for plug in hub.plugs.values():
        _new(plug)


class T1203LiberateSwitch(T1203LiberateEntity, SwitchEntity):
    _attr_device_class = SwitchDeviceClass.OUTLET
    _attr_name = None  # use the device name

    def __init__(self, hub, plug) -> None:
        super().__init__(hub, plug, "relay")

    @property
    def is_on(self) -> bool | None:
        return self.plug.is_on

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.hub.async_set_state(self.plug.device_id, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.hub.async_set_state(self.plug.device_id, False)
