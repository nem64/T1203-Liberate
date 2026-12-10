"""Power, energy and Wi-Fi signal sensors for T1203-Liberate."""
from __future__ import annotations

from decimal import Decimal

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import (
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    EntityCategory,
    UnitOfEnergy,
    UnitOfPower,
)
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
        async_add_entities([
            T1203LiberatePower(hub, plug),
            T1203LiberateEnergy(hub, plug),
            T1203LiberateSignal(hub, plug),
        ])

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


class T1203LiberatePower(T1203LiberateEntity, SensorEntity):
    """Live power, from status reports (polled every STATUS_POLL_INTERVAL seconds)."""

    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 1

    def __init__(self, hub, plug) -> None:
        super().__init__(hub, plug, "power")

    @property
    def native_value(self) -> float | None:
        return self.plug.power_w


class T1203LiberateEnergy(T1203LiberateEntity, RestoreSensor):
    """Total energy: whole-Wh deltas from the plug's electric reports, kept across restarts."""

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.WATT_HOUR
    _attr_suggested_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_suggested_display_precision = 3

    def __init__(self, hub, plug) -> None:
        super().__init__(hub, plug, "energy")
        self._base_wh = 0.0

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_sensor_data()
        if last is not None and isinstance(last.native_value, (int, float, Decimal)):
            self._base_wh = float(last.native_value)

    @property
    def native_value(self) -> float:
        return self._base_wh + self.plug.energy_wh_since_start
