"""MQTT hub: replaces the eufy cloud for patched T12xx plugs."""
from __future__ import annotations

import itertools
from functools import partial
import logging
import time
from datetime import timedelta
from dataclasses import dataclass, field

from homeassistant.components import mqtt
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.util import dt as dt_util

from . import protocol as p
from .const import (
    SIGNAL_DEVICE_UPDATE,
    SIGNAL_NEW_DEVICE,
    STATUS_POLL_INTERVAL,
    SUB_DEV_CMD,
    SUB_PUH,
    SUB_WILL,
    TIME_SYNC_MIN_INTERVAL,
)

REQUERY_DELAY = 3  # seconds

_LOGGER = logging.getLogger(__name__)


@dataclass
class PlugState:
    device_id: str
    model: str
    available: bool = False
    is_on: bool | None = None
    signal: int | None = None
    power_w: float | None = None
    # Wh reported since HA started; the energy sensor adds its restored total on top
    energy_wh_since_start: int = 0
    last_electric_session: int | None = field(default=None, repr=False)
    firmware: str | None = None
    ip: str | None = None
    ssid: str | None = None
    last_seen: float = 0.0
    last_time_sync: float = field(default=0.0, repr=False)


class T1203LiberateHub:
    """Owns the MQTT subscriptions and per-plug state."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.plugs: dict[str, PlugState] = {}
        self._unsubs: list = []
        self._requery: dict[str, object] = {}
        self._session = itertools.count(1000)

    # ------------------------------------------------------------ lifecycle --
    async def async_start(self) -> None:
        for topic in (SUB_DEV_CMD, SUB_WILL, SUB_PUH):
            self._unsubs.append(
                await mqtt.async_subscribe(self.hass, topic, self._on_message, qos=1, encoding=None)
            )
        self._unsubs.append(
            async_track_time_interval(self.hass, self._poll, timedelta(seconds=STATUS_POLL_INTERVAL))
        )

    async def async_stop(self) -> None:
        for unsub in [*self._unsubs, *self._requery.values()]:
            unsub()
        self._unsubs.clear()
        self._requery.clear()

    # ------------------------------------------------------------- commands --
    def _next_session(self) -> int:
        return next(self._session) & 0x7FFFFFFF

    async def _publish(self, plug: PlugState, kind: str, payload: bytes) -> None:
        topic = p.Topic(plug.model, plug.device_id, kind).sibling(kind)
        await mqtt.async_publish(self.hass, topic, payload, qos=1, retain=False, encoding=None)

    async def async_set_state(self, device_id: str, on: bool) -> None:
        plug = self.plugs[device_id]
        await self._publish(plug, "SUB_MESSAGE", p.encode_set_state(self._next_session(), on))

    async def async_query(self, device_id: str) -> None:
        plug = self.plugs[device_id]
        await self._publish(plug, "SUB_MESSAGE", p.encode_query(self._next_session()))

    async def async_time_sync(self, device_id: str, force: bool = False) -> None:
        plug = self.plugs[device_id]
        now = time.monotonic()
        if not force and now - plug.last_time_sync < TIME_SYNC_MIN_INTERVAL:
            return
        plug.last_time_sync = now
        await self._publish(plug, "SUB_MESSAGE", p.encode_time_sync(self._next_session(), dt_util.now()))

    @callback
    def _poll(self, _now=None) -> None:
        """Ask every online plug for its status (live power is only sent on request)."""
        for plug in self.plugs.values():
            if plug.available:
                self.hass.async_create_task(self.async_query(plug.device_id))

    # ------------------------------------------------------------- incoming --
    def _plug_for(self, topic: p.Topic) -> PlugState:
        plug = self.plugs.get(topic.device_id)
        if plug is None:
            plug = self.plugs[topic.device_id] = PlugState(topic.device_id, topic.model)
            _LOGGER.info("Discovered eufy plug %s (%s)", topic.device_id, topic.model)
            async_dispatcher_send(self.hass, SIGNAL_NEW_DEVICE, plug)
        return plug

    @callback
    def _on_message(self, msg: mqtt.ReceiveMessage) -> None:
        topic = p.Topic.parse(msg.topic)
        if topic is None:
            return
        payload = msg.payload if isinstance(msg.payload, bytes) else str(msg.payload).encode()
        try:
            if topic.kind == "WILL":
                self._handle_will(topic, payload)
            elif topic.kind == "DEV_CMD":
                self._handle_dev_cmd(topic, payload)
            elif topic.kind == "PUH_MESSAGE":
                self._handle_puh(topic, payload)
        except ValueError as err:
            _LOGGER.debug("Undecodable %s payload %s: %s", msg.topic, payload.hex(), err)

    def _changed(self, plug: PlugState) -> None:
        async_dispatcher_send(self.hass, SIGNAL_DEVICE_UPDATE.format(plug.device_id))

    def _handle_will(self, topic: p.Topic, payload: bytes) -> None:
        plug = self._plug_for(topic)
        online = payload.strip() == b"Online"
        if online != plug.available:
            plug.available = online
            self._changed(plug)
        if online:
            # (re)connected or HA just started: sync clock and fetch state
            self.hass.async_create_task(self.async_time_sync(plug.device_id, force=True))
            self.hass.async_create_task(self.async_query(plug.device_id))
            # HA sends each subscription separately, so the reply to this first query can
            # arrive before the PUH_MESSAGE subscription is active; ask again if needed.
            if cancel := self._requery.pop(plug.device_id, None):
                cancel()
            self._requery[plug.device_id] = async_call_later(
                self.hass, REQUERY_DELAY, partial(self._requery_if_unknown, plug.device_id)
            )

    @callback
    def _requery_if_unknown(self, device_id: str, _now=None) -> None:
        self._requery.pop(device_id, None)
        plug = self.plugs.get(device_id)
        if plug and plug.available and plug.is_on is None:
            self.hass.async_create_task(self.async_query(device_id))

    def _handle_dev_cmd(self, topic: p.Topic, payload: bytes) -> None:
        plug = self._plug_for(topic)
        info = p.decode_dev_connect(payload)
        if info.type == 3:  # device info report (bind reports, type 1, are ignored)
            plug.firmware = info.firmware or plug.firmware
            plug.ip = info.ip or plug.ip
            plug.ssid = info.ssid or plug.ssid
            if info.reset_reason:
                _LOGGER.debug("Plug %s reset reason %s", plug.device_id, info.reset_reason)
            self._changed(plug)

    def _handle_puh(self, topic: p.Topic, payload: bytes) -> None:
        plug = self._plug_for(topic)
        dm = p.decode_dev_message(payload)
        plug.last_seen = time.time()
        if not plug.available:
            plug.available = True
        if dm.kind == p.STATUS:
            plug.is_on = dm.is_on
            if dm.signal is not None:
                plug.signal = dm.signal
            if dm.power_w is not None:
                plug.power_w = dm.power_w
            if dm.heartbeat_seq is not None:
                self.hass.async_create_task(
                    self._publish(plug, "SUB_MESSAGE", p.encode_heartbeat_ack(dm.session_id, dm.heartbeat_seq))
                )
        elif dm.kind == p.NOTIFY and dm.notify_type in (p.NOTIFY_HELLO, p.NOTIFY_NEED_SYNC):
            self.hass.async_create_task(self.async_time_sync(plug.device_id))
        elif dm.kind == p.ELECTRIC:
            # unacked reports are retransmitted with the same session id: count each once
            if dm.session_id != plug.last_electric_session and dm.energy_wh:
                plug.energy_wh_since_start += dm.energy_wh
            plug.last_electric_session = dm.session_id
            self.hass.async_create_task(
                self._publish(plug, "SUB_MESSAGE", p.encode_electric_ack(dm.session_id))
            )
        self._changed(plug)
