"""Base entity for T1203-Liberate."""
from __future__ import annotations

from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC, DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity

from .const import DOMAIN, MANUFACTURER, SIGNAL_DEVICE_UPDATE
from .hub import T1203LiberateHub, PlugState


def _mac_from_id(device_id: str) -> str | None:
    """Device ids look like A118272C01 + last 3 MAC bytes (58:b3:fc OUI)."""
    tail = device_id[-6:].lower()
    try:
        int(tail, 16)
    except ValueError:
        return None
    return "58:b3:fc:" + ":".join(tail[i:i + 2] for i in range(0, 6, 2))


class T1203LiberateEntity(Entity):
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, hub: T1203LiberateHub, plug: PlugState, key: str) -> None:
        self.hub = hub
        self.plug = plug
        self._attr_unique_id = f"{plug.device_id}_{key}"
        mac = _mac_from_id(plug.device_id)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, plug.device_id)},
            connections={(CONNECTION_NETWORK_MAC, mac)} if mac else set(),
            manufacturer=MANUFACTURER,
            model=plug.model,
            name=f"eufy {plug.model} {plug.device_id[-4:]}",
            serial_number=plug.device_id,
        )

    @property
    def available(self) -> bool:
        return self.plug.available

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_DEVICE_UPDATE.format(self.plug.device_id), self._handle_update
            )
        )

    @callback
    def _handle_update(self) -> None:
        if self.plug.firmware and self.device_entry and self.device_entry.sw_version != self.plug.firmware:
            dr.async_get(self.hass).async_update_device(self.device_entry.id, sw_version=self.plug.firmware)
        self.async_write_ha_state()
