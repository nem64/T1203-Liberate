"""T1203-Liberate: cloud-free push control of patched eufy T12xx plugs over MQTT."""
from __future__ import annotations

from homeassistant.components import mqtt
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady

from .hub import T1203LiberateHub

PLATFORMS = [Platform.SWITCH, Platform.SENSOR]

type T1203LiberateConfigEntry = ConfigEntry[T1203LiberateHub]


async def async_setup_entry(hass: HomeAssistant, entry: T1203LiberateConfigEntry) -> bool:
    if not await mqtt.async_wait_for_mqtt_client(hass):
        raise ConfigEntryNotReady("MQTT integration is not available")
    hub = T1203LiberateHub(hass)
    entry.runtime_data = hub
    # platforms first so they are listening for discovery before retained messages arrive
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await hub.async_start()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: T1203LiberateConfigEntry) -> bool:
    await entry.runtime_data.async_stop()
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
