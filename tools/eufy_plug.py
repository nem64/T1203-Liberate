#!/usr/bin/env python3
"""Local-only control for eufy Smart Plugs (T1201 / T1202 / T1203 / T1211).

No eufy app or cloud account needed.

  provision   Run while this computer is joined to the plug's setup hotspot
              ("eufy Smart Plug_XXXX", plug at 192.168.1.1). Sends your Wi-Fi
              credentials over UDP 55555 and receives the plug's local key
              ("keycode"), which is saved to plugs.json.
  status/on/off/toggle
              Control the plug on your LAN over TCP 55556 (the "lakeside"
              protocol), authenticated with the saved keycode.

Protocol notes (recovered from the EufyHome / eufy Clean Android app):
  * Both channels use AES-128-CBC with a fixed key/IV, zero padding.
  * Provisioning (UDP 55555 on 192.168.1.1), protobuf LocalInfo.LocalMessage:
        app -> plug : {1 magicNum:uint32 random, 2 commType=APP_TRANS_PASSWD(0),
                       3 PasswdMessage{1 ssid, 2 password, 3 app_usr_id, 4 transactionId}}
        plug -> app : u16le length + {commType=DEV_ACK_INFO(1),
                       4 StatusMessage{1 status=DATA_CORRECT(1), 2 keycode}}
        app -> plug : {commType=APP_ACK_INFO(2),
                       4 StatusMessage{1 status=REV_KEYCODE_SUCCESS(2), 2 keycode}}
  * Control (TCP 55556): google/python-lakeside T1201Packet, code = keycode.
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import random
import select
import socket
import struct
import sys
import time

from Crypto.Cipher import AES

KEY = bytes.fromhex("244e6d8a56ac879124432d8b6cbca2c4")
IV = bytes.fromhex("772456f2a7664cf3392c3597e93e5747")

SETUP_IP = "192.168.1.1"
SETUP_PORT = 55555
CONTROL_PORT = 55556
CONFIG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "plugs.json")

# --------------------------------------------------------------------------
# crypto + minimal protobuf
# --------------------------------------------------------------------------


def encrypt(raw: bytes) -> bytes:
    raw += b"\0" * ((16 - len(raw) % 16) % 16)
    return AES.new(KEY, AES.MODE_CBC, IV).encrypt(raw)


def decrypt(data: bytes) -> bytes:
    data = data[: len(data) // 16 * 16]
    return AES.new(KEY, AES.MODE_CBC, IV).decrypt(data)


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


def pb_int(field: int, value: int) -> bytes:
    return _varint(field << 3) + _varint(value)


def pb_bytes(field: int, value) -> bytes:
    if isinstance(value, str):
        value = value.encode()
    return _varint((field << 3) | 2) + _varint(len(value)) + value


def pb_parse(buf: bytes) -> dict:
    """Parse one protobuf message into {field: [values]} (bytes or int)."""
    out: dict[int, list] = {}
    i = 0
    while i < len(buf):
        key = shift = 0
        while True:
            c = buf[i]
            i += 1
            key |= (c & 0x7F) << shift
            shift += 7
            if not c & 0x80:
                break
        field, wt = key >> 3, key & 7
        if field == 0:
            break
        if wt == 0:
            v = shift = 0
            while True:
                c = buf[i]
                i += 1
                v |= (c & 0x7F) << shift
                shift += 7
                if not c & 0x80:
                    break
        elif wt == 2:
            ln = shift = 0
            while True:
                c = buf[i]
                i += 1
                ln |= (c & 0x7F) << shift
                shift += 7
                if not c & 0x80:
                    break
            v = buf[i : i + ln]
            i += ln
        elif wt == 5:
            v = struct.unpack_from("<I", buf, i)[0]
            i += 4
        elif wt == 1:
            v = struct.unpack_from("<Q", buf, i)[0]
            i += 8
        else:
            raise ValueError(f"unsupported wire type {wt}")
        out.setdefault(field, []).append(v)
    return out


def _first(msg: dict, field: int, default=None):
    v = msg.get(field)
    return v[0] if v else default


def decode_framed(data: bytes) -> dict:
    """Device->app frames are u16le length + protobuf, encrypted."""
    plain = decrypt(data)
    (n,) = struct.unpack_from("<H", plain, 0)
    return pb_parse(plain[2 : 2 + n])


# --------------------------------------------------------------------------
# provisioning (UDP 55555, plug in setup-hotspot mode)
# --------------------------------------------------------------------------

APP_TRANS_PASSWD, DEV_ACK_INFO, APP_ACK_INFO = 0, 1, 2
DATA_CORRECT, REV_KEYCODE_SUCCESS = 1, 2


def _magic() -> int:
    return random.getrandbits(32)


def build_passwd_msg(ssid: str, password: str, user_id: str, trans_id: str) -> bytes:
    pm = pb_bytes(1, ssid) + pb_bytes(2, password) + pb_bytes(3, user_id) + pb_bytes(4, trans_id)
    return pb_int(1, _magic()) + pb_int(2, APP_TRANS_PASSWD) + pb_bytes(3, pm)


def build_ack_msg(keycode: bytes) -> bytes:
    sm = pb_int(1, REV_KEYCODE_SUCCESS) + pb_bytes(2, keycode)
    return pb_int(1, _magic()) + pb_int(2, APP_ACK_INFO) + pb_bytes(4, sm)


def _udp_socket() -> socket.socket:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, "SO_REUSEPORT"):
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    s.bind(("0.0.0.0", SETUP_PORT))
    return s


def _recv_from_plug(s: socket.socket, timeout: float):
    end = time.time() + timeout
    while time.time() < end:
        r, _, _ = select.select([s], [], [], max(0.0, end - time.time()))
        if not r:
            break
        data, addr = s.recvfrom(4096)
        if addr[0] != SETUP_IP or len(data) % 16:
            continue  # our own packets / plain echoes
        try:
            return decode_framed(data)
        except Exception:
            continue
    return None


def provision(ssid: str, password: str, name: str, retries: int = 5, verbose: bool = True,
              user_id: str | None = None, trans_id: str | None = None) -> dict:
    user_id = user_id or "local-" + os.urandom(6).hex()
    trans_id = trans_id or str(int(time.time() * 1000))
    s = _udp_socket()
    keycode = None
    try:
        for attempt in range(1, retries + 1):
            s.sendto(encrypt(build_passwd_msg(ssid, password, user_id, trans_id)), (SETUP_IP, SETUP_PORT))
            msg = _recv_from_plug(s, 3.0)
            if not msg:
                if verbose:
                    print(f"  no reply (attempt {attempt}/{retries})")
                continue
            if _first(msg, 2) != DEV_ACK_INFO or 4 not in msg:
                if verbose:
                    print(f"  unexpected reply: {msg}")
                continue
            st = pb_parse(_first(msg, 4))
            status = _first(st, 1)
            keycode = _first(st, 2)
            if status != DATA_CORRECT or not keycode:
                raise RuntimeError(f"plug rejected credentials (status={status})")
            break
        if not keycode:
            raise RuntimeError("plug did not answer; is this computer on its setup hotspot?")
        if verbose:
            print(f"  plug accepted credentials, local key: {keycode.decode()}")
        # tell the plug we got the key; it then leaves setup mode and joins Wi-Fi
        ack = encrypt(build_ack_msg(keycode))
        for _ in range(3):
            s.sendto(ack, (SETUP_IP, SETUP_PORT))
            reply = _recv_from_plug(s, 1.0)
            if reply and verbose:
                print(f"  ack reply: {reply}")
    finally:
        s.close()

    cfg = load_config()
    cfg[name] = {"keycode": keycode.decode(), "host": None, "ssid": ssid,
                 "provisioned_at": int(time.time()), "app_usr_id": user_id, "transaction_id": trans_id}
    save_config(cfg)
    return cfg[name]


# --------------------------------------------------------------------------
# LAN control (TCP 55556, lakeside protocol)
# --------------------------------------------------------------------------


class Plug:
    def __init__(self, host: str, code: str, timeout: float = 5.0):
        self.host, self.code, self.timeout = host, code, timeout
        self.sock: socket.socket | None = None

    def connect(self):
        self.sock = socket.create_connection((self.host, CONTROL_PORT), timeout=self.timeout)

    def close(self):
        if self.sock:
            self.sock.close()
            self.sock = None

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *a):
        self.close()

    def _xfer(self, raw: bytes, want_reply: bool = True):
        assert self.sock
        self.sock.sendall(encrypt(raw))
        if not want_reply:
            return None
        data = self.sock.recv(1024)
        if not data:
            raise ConnectionError("plug closed the connection")
        return decode_framed(data)

    def _sequence(self) -> int:
        seq = random.randrange(3_000_000)
        pkt = pb_int(1, seq) + pb_bytes(2, self.code) + pb_bytes(3, pb_int(1, 0))
        resp = self._xfer(pkt)
        return (_first(resp, 1, seq) + 1) & 0xFFFFFFFF

    def is_on(self) -> bool:
        seq = self._sequence()
        pkt = pb_int(1, seq) + pb_bytes(2, self.code) + pb_bytes(5, pb_int(1, 1))
        resp = self._xfer(pkt)
        info = pb_parse(_first(resp, 5, b""))
        packet = pb_parse(_first(info, 2, b""))
        status = pb_parse(_first(packet, 5, b""))
        return bool(_first(status, 2, 0))

    def set_power(self, on: bool):
        seq = self._sequence()
        switchset = pb_int(1, 7) + pb_int(2, 1 if on else 0)
        packet = pb_int(1, 100) + pb_bytes(3, switchset)
        info = pb_int(1, 0) + pb_bytes(2, packet)
        pkt = pb_int(1, seq) + pb_bytes(2, self.code) + pb_bytes(5, info)
        self._xfer(pkt, want_reply=False)


# --------------------------------------------------------------------------
# config + CLI
# --------------------------------------------------------------------------


def load_config() -> dict:
    if os.path.exists(CONFIG):
        with open(CONFIG) as f:
            return json.load(f)
    return {}


def save_config(cfg: dict):
    tmp = CONFIG + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cfg, f, indent=2)
    os.replace(tmp, CONFIG)
    os.chmod(CONFIG, 0o600)


def _plug_from_args(a) -> Plug:
    cfg = load_config().get(a.name, {})
    host = a.host or cfg.get("host")
    code = a.code or cfg.get("keycode")
    if not host or not code:
        sys.exit(f"need --host and --code (or a '{a.name}' entry with host+keycode in {CONFIG})")
    if a.host and a.name in load_config():
        c = load_config()
        c[a.name]["host"] = a.host
        save_config(c)
    return Plug(host, code)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("provision", help="send Wi-Fi credentials to a plug in setup mode")
    p.add_argument("--ssid", required=True, help="2.4 GHz Wi-Fi network name")
    p.add_argument("--name", default="plug", help="name to save this plug under")
    p.add_argument("--user-id", help="app_usr_id to embed (cloud account id; default random)")
    p.add_argument("--trans-id", help="transactionId / bind nonce (default: timestamp)")

    for c in ("status", "on", "off", "toggle"):
        q = sub.add_parser(c)
        q.add_argument("--name", default="plug")
        q.add_argument("--host", help="plug IP on your LAN (saved for next time)")
        q.add_argument("--code", help="local key (default: from plugs.json)")

    a = ap.parse_args()
    if a.cmd == "provision":
        pw = os.environ.get("EUFY_WIFI_PASSWORD") or getpass.getpass(f"Password for '{a.ssid}': ")
        info = provision(a.ssid, pw, a.name, user_id=a.user_id, trans_id=a.trans_id)
        print(f"Saved to {CONFIG}: {json.dumps({k: v for k, v in info.items()})}")
        print("The plug should now join your Wi-Fi. Find its IP (DHCP lease for MAC prefix 58:b3:fc)"
              " and run: eufy_plug.py status --host <ip>")
        return

    with _plug_from_args(a) as plug:
        if a.cmd == "status":
            print("on" if plug.is_on() else "off")
        elif a.cmd in ("on", "off"):
            plug.set_power(a.cmd == "on")
            time.sleep(0.3)
            print("on" if plug.is_on() else "off")
        elif a.cmd == "toggle":
            plug.set_power(not plug.is_on())
            time.sleep(0.3)
            print("on" if plug.is_on() else "off")


if __name__ == "__main__":
    main()
