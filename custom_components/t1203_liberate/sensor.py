"""Diagnostic sensors for T1203-Liberate."""
from __future__ import annotations

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import SIGNAL_STRENGTH_DECIBELS_MILLIWATT, EntityCategory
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
        async_add_entities([T1203LiberateSignal(hub, plug), T1203LiberatePowerRaw(hub, plug)])

    entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_NEW_DEVICE, _new))
    for plug in hub.plugs.values():
        _new(plug)


class T1203LiberateSignal(T1203LiberateEntity, SensorEntity):
    _attr_translation_key = "signal"
    _attr_device_class = SensorDeviceClass.SIGNAL_STRENGTH
    _attr_native_unit_of_measurement = SIGNAL_STRENGTH_DECIBELS_MILLIWATT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, hub, plug) -> None:
        super().__init__(hub, plug, "signal")

    @property
    def native_value(self) -> int | None:
        return self.plug.signal

    @property
    def extra_state_attributes(self) -> dict:
        return {k: v for k, v in (("ip", self.plug.ip), ("ssid", self.plug.ssid)) if v}


class T1203LiberatePowerRaw(T1203LiberateEntity, SensorEntity):
    """Raw 'power' field from status reports. Units unverified (UK T1203 may not meter)."""

    _attr_translation_key = "power_raw"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(self, hub, plug) -> None:
        super().__init__(hub, plug, "power_raw")

    @property
    def native_value(self) -> int | None:
        return self.plug.power_raw
