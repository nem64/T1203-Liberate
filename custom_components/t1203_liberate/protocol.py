"""eufy T12xx smart-plug MQTT protocol (plaintext nanopb protobuf).

Reverse-engineered from eufy T1203 firmware 1.4.1.
No Home Assistant imports here so the codec can be tested standalone.

Topics (prefix DEVICE/<model>/<device_id>/):
  plug -> broker: DEV_CMD (retained connect/bind report), WILL ("Online"/"Offline",
                  retained), PUH_MESSAGE (DevMessage: notify/status/electric)
  broker -> plug: SUB_MESSAGE (ServerMessage), SERVER_CMD (ServerCmd)
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field
from datetime import datetime

TOPIC_ROOT = "DEVICE"

# DevMessage payload kinds
NOTIFY, STATUS, ELECTRIC = "notify", "status", "electric"
NOTIFY_HELLO, NOTIFY_APPLIED, NOTIFY_NEED_SYNC, NOTIFY_AWAY_APPLIED = 0x0, 0x2, 0xC, 0xE
SERVER_CMD_UNBIND, SERVER_CMD_SET_LOCAL_CODE = 1, 2


# ---------------------------------------------------------------- protobuf ---
def _varint(n: int) -> bytes:
    n &= (1 << 64) - 1
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def pb_int(field_no: int, value: int) -> bytes:
    return _varint(field_no << 3) + _varint(value)


def pb_bytes(field_no: int, value: bytes | str) -> bytes:
    if isinstance(value, str):
        value = value.encode()
    return _varint((field_no << 3) | 2) + _varint(len(value)) + value


def pb_parse(buf: bytes) -> dict[int, list]:
    """Parse one protobuf message into {field: [values]} (int or bytes)."""
    out: dict[int, list] = {}
    i, n = 0, len(buf)

    def varint() -> int:
        nonlocal i
        v = shift = 0
        while True:
            if i >= n:
                raise ValueError("truncated varint")
            c = buf[i]
            i += 1
            v |= (c & 0x7F) << shift
            shift += 7
            if not c & 0x80:
                return v

    while i < n:
        key = varint()
        fno, wt = key >> 3, key & 7
        if fno == 0:
            break
        if wt == 0:
            val = varint()
        elif wt == 2:
            ln = varint()
            if i + ln > n:
                raise ValueError("truncated bytes field")
            val = buf[i:i + ln]
            i += ln
        elif wt == 5:
            val = struct.unpack_from("<I", buf, i)[0]
            i += 4
        elif wt == 1:
            val = struct.unpack_from("<Q", buf, i)[0]
            i += 8
        else:
            raise ValueError(f"unsupported wire type {wt}")
        out.setdefault(fno, []).append(val)
    return out


def _signed(v: int) -> int:
    """protobuf int32 negative values arrive as 64-bit two's complement."""
    return v - (1 << 64) if v >= 1 << 63 else v


def _first(m: dict, f: int, default=None):
    v = m.get(f)
    return v[0] if v else default


# ------------------------------------------------------------------ topics ---
@dataclass(frozen=True)
class Topic:
    model: str
    device_id: str
    kind: str  # DEV_CMD, WILL, PUH_MESSAGE, SUB_MESSAGE, SERVER_CMD

    @classmethod
    def parse(cls, topic: str) -> "Topic | None":
        parts = topic.split("/")
        if len(parts) != 4 or parts[0] != TOPIC_ROOT:
            return None
        return cls(parts[1], parts[2], parts[3])

    def sibling(self, kind: str) -> str:
        return f"{TOPIC_ROOT}/{self.model}/{self.device_id}/{kind}"


# ---------------------------------------------------------- plug -> broker ---
@dataclass
class DevMessage:
    session_id: int
    kind: str | None
    fields: dict[int, int] = field(default_factory=dict)

    # convenience accessors for STATUS
    @property
    def is_on(self) -> bool | None:
        return bool(self.fields.get(2)) if self.kind == STATUS else None

    @property
    def power_w(self) -> float | None:
        """Status field 3: live power in mW (calibration factor x meter pulse rate)."""
        v = self.fields.get(3) if self.kind == STATUS else None
        return None if v is None else v / 1000

    @property
    def energy_wh(self) -> int | None:
        """Electric field 2: whole Wh used since the previous (acked) electric report."""
        return self.fields.get(2) if self.kind == ELECTRIC else None

    @property
    def on_time_s(self) -> int | None:
        """Electric field 3: seconds the relay was on since the previous report."""
        return self.fields.get(3) if self.kind == ELECTRIC else None

    @property
    def signal(self) -> int | None:
        """Status field 4: Wi-Fi RSSI in dBm (observed -61..-65)."""
        return self.fields.get(4) if self.kind == STATUS else None

    @property
    def heartbeat_seq(self) -> int | None:
        """Status field 5 (a millisecond tick); echoed back in the status ack."""
        return self.fields.get(5) if self.kind == STATUS else None

    @property
    def notify_type(self) -> int | None:
        return self.fields.get(1) if self.kind == NOTIFY else None


def decode_dev_message(payload: bytes) -> DevMessage:
    m = pb_parse(payload)
    sid = _signed(_first(m, 1, 0))
    for fno, kind in ((2, NOTIFY), (3, STATUS), (4, ELECTRIC)):
        if fno in m:
            inner = pb_parse(m[fno][0])
            return DevMessage(sid, kind, {k: _signed(v[0]) for k, v in inner.items() if isinstance(v[0], int)})
    return DevMessage(sid, None)


@dataclass
class DevConnect:
    type: int
    device_id: str | None = None
    firmware: str | None = None
    ip: str | None = None
    ssid: str | None = None
    reset_reason: int | None = None


def decode_dev_connect(payload: bytes) -> DevConnect:
    m = pb_parse(payload)
    dc = DevConnect(type=_first(m, 1, 0), reset_reason=_first(m, 4))
    if 2 in m:
        info = pb_parse(m[2][0])
        dc.device_id = _first(info, 1, b"").decode(errors="replace") or None
        fw = _first(info, 2)
        if fw is not None:
            dc.firmware = f"{fw >> 8}.{fw & 0xFF}"
        ip = _first(info, 3)
        if ip is not None:
            dc.ip = ".".join(str(b) for b in ip.to_bytes(4, "big"))
        ssid = _first(info, 4)
        dc.ssid = ssid.decode(errors="replace") if ssid else None
    return dc


# ---------------------------------------------------------- broker -> plug ---
def _server_message(session_id: int, field_no: int, body: bytes) -> bytes:
    return pb_int(1, session_id & 0xFFFFFFFFFFFFFFFF) + pb_bytes(field_no, body)


def encode_set_state(session_id: int, on: bool) -> bytes:
    return _server_message(session_id, 3, pb_int(1, 0) + pb_int(2, 1 if on else 0))


def encode_query(session_id: int) -> bytes:
    return _server_message(session_id, 6, pb_int(1, 0x11))


def encode_heartbeat_ack(session_id: int, seq: int) -> bytes:
    return _server_message(session_id, 5, pb_int(1, 0x10) + pb_int(2, seq & 0xFFFFFFFFFFFFFFFF))


def encode_electric_ack(session_id: int) -> bytes:
    return pb_int(1, session_id & 0xFFFFFFFFFFFFFFFF) + pb_int(4, 15)


def encode_time_sync(session_id: int, now: datetime) -> bytes:
    tm = (pb_int(1, now.year) + pb_int(2, now.month) + pb_int(3, now.day)
          + pb_int(4, now.isoweekday() % 7) + pb_int(5, now.hour)
          + pb_int(6, now.minute) + pb_int(7, now.second))
    return _server_message(session_id, 2, pb_int(1, 0) + pb_bytes(2, tm))


def encode_server_cmd(cmd: int, code: str | None = None) -> bytes:
    return pb_int(1, cmd) + (pb_bytes(2, code) if code else b"")
