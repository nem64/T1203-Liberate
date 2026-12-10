#!/usr/bin/env python3
"""Build a patched T1203 v1.4.1 OTA image.

Patches (all fixed-size, no code moved):
  * TLS: ssl_set_authmode(ssl, 2 /*REQUIRED*/) -> 0 /*NONE*/ at both call sites,
    so the plug accepts any broker certificate (self-signed, no CA needed).
  * MQTT password: `add r0,sp,#0x18` (pointer to the AES-derived binary password)
    at 0x10013786 -> `ldr r0,[pc,#0x2d0]` (pointer to the device-id string from the
    existing literal at 0x10013a58). The plug then logs in with
    username = password = device id (16 printable chars), which the Home Assistant
    Mosquitto add-on `logins` can represent.
  * --mqtt-user U --mqtt-pass P (optional, together): one shared MQTT login for all
    plugs instead of username = password = device id. Client id/topics stay per device.
      - U / P are written over two TLS-failure log strings (0x1001a5fc, 49 chars max;
        0x1001a630, 61 chars max), only printed if ssl_init/ssl_client_ext_init fail
      - literal pool words 0x10013a7c / 0x10013a74 (only used by the now-unused AES
        password derivation) are repointed at them
      - username: `ldr r0,[=devid]` @0x100136f8 -> `ldr r0,[0x10013a7c]`
      - password: @0x10013786 `ldr r0,[0x10013a74]; str r0,[sp,#0x8c]` (password.cstring)
      - the AES-CBC password derivation call @0x1001376e is skipped (`movs r0,#0; nop`):
        CBC writes the updated IV back into the IV buffer, which would clobber the
        username string now referenced by the old IV literal
      - password.lenstring.len is set to 0: Paho's writeMQTTString() prefers lenstring
        when len > 0, while MQTTstrlen() prefers cstring (mismatch -> truncated CONNECT)
  * --no-tls (optional): plain MQTT instead of TLS, using code already in the image:
      - tls_connect @0x1001a3a0: after the TCP connect succeeds, branch to the
        function's `return 0` epilogue (skips ssl_init/setup/handshake)
      - mqtt read  @0x1001a0cc: ssl_read(&n->ssl,...)  -> net_recv(&n->fd,...)
      - mqtt write @0x1001a168: ssl_write(&n->ssl,...) -> net_send(&n->fd,...)
    (net_recv/net_send are the lwip socket wrappers PolarSSL itself used as its BIO.)
    Default port becomes 1883.
  * --port N (optional, default 443, or 1883 with --no-tls): re-encode `movw r2,#0x1bb` at 0x10019690
    (the only place the broker port is set, passed to tls_connect).
  * --broker HOST (mandatory): replace the hard-coded "new-broker.eufylife.com"
    with your own DNS record or an IPv4 address (max 23 chars). The plug resolves
    it with the DNS server it gets from DHCP (lwIP tries ipaddr_addr() first, so a
    literal IP needs no DNS at all).
The image checksum (u32 additive sum, last 4 bytes) is recomputed.

Input must be eufy's stock T1203 v1.4.1 OTA image (MD5 below); anything else is refused,
because every patch is at a fixed address. It is not redistributed here - download it from
eufy's update CDN (see README) into firmware/.

usage: patch_fw.py --broker 192.168.1.10 [--no-tls] [--port N] [--mqtt-user U --mqtt-pass P]
                   [--src stock.bin] [-o out.bin]
"""
import argparse
import hashlib
import ipaddress
import os
import re
import struct
import sys

FW_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "firmware")
SRC = os.path.normpath(os.path.join(FW_DIR, "Eufy_T1203_V1.4.1_OTA_MP.bin"))
SRC_MD5 = "8523a31e7fd2723f4555d856be679c2d"
SRC_URL = "https://d3pkbgk01oouhl.cloudfront.net/upgrade/prod/1596175979243077_Eufy_T1203_V1.4.1_OTA_MP.bin"
BASE = 0x10006000
HDR = 0x10  # OTA header before the code segment


def off(addr):
    return addr - BASE + HDR


# (address, expected bytes, new bytes, description)
TLS_PATCHES = [
    (0x1001A3D2, b"\x02\x21", b"\x00\x21", "tls_connect: movs r1,#2 -> #0 (authmode NONE)"),
    (0x100210D2, b"\x02\x21", b"\x00\x21", "ssl_client_ext_setup: movs r1,#2 -> #0 (authmode NONE)"),
]
MQTT_PW_PATCH = (0x10013786, b"\x06\xa8", b"\xb4\x48",
                 "mqtt_task_main: password = &aes_out -> password = device id (ldr r0,[pc,#0x2d0])")
PORT_ADDR = 0x10019690  # movw r2,#imm16 (Thumb-2 T3), r2 = port argument of tls_connect


def movw(rd, imm16):
    """Encode Thumb-2 MOVW Rd,#imm16 (T3) as 4 little-endian bytes."""
    imm4, i, imm3, imm8 = imm16 >> 12, (imm16 >> 11) & 1, (imm16 >> 8) & 7, imm16 & 0xFF
    hw1 = 0xF240 | (i << 10) | imm4
    hw2 = (imm3 << 12) | (rd << 8) | imm8
    return struct.pack("<HH", hw1, hw2)


def bl(src, dst):
    """Encode Thumb-2 BL (T1) at src to dst."""
    off = dst - (src + 4)
    assert -(1 << 24) <= off < (1 << 24) and off % 2 == 0
    off &= (1 << 25) - 1
    s_, i1, i2 = (off >> 24) & 1, (off >> 23) & 1, (off >> 22) & 1
    j1, j2 = (~i1 ^ s_) & 1, (~i2 ^ s_) & 1
    hw1 = 0xF000 | (s_ << 10) | ((off >> 12) & 0x3FF)
    hw2 = 0xD000 | (j1 << 13) | (j2 << 11) | ((off >> 1) & 0x7FF)
    return struct.pack("<HH", hw1, hw2)


def b_short(src, dst):
    """Encode 16-bit Thumb B (T2)."""
    off = dst - (src + 4)
    assert -2048 <= off < 2048 and off % 2 == 0
    return struct.pack("<H", 0xE000 | ((off >> 1) & 0x7FF))


def addw(rd, rn, imm12):
    """Encode Thumb-2 ADDW Rd,Rn,#imm12 (T4)."""
    hw1 = 0xF200 | (((imm12 >> 11) & 1) << 10) | rn
    hw2 = (((imm12 >> 8) & 7) << 12) | (rd << 8) | (imm12 & 0xFF)
    return struct.pack("<HH", hw1, hw2)


ADD_R0_R4_16 = b"\x04\xf1\x10\x00"   # add.w r0,r4,#0x10
ADD_R0_R5_16 = b"\x05\xf1\x10\x00"   # add.w r0,r5,#0x10
SSL_READ, SSL_WRITE, NET_RECV, NET_SEND = 0x10020CC4, 0x10020DC4, 0x1002198A, 0x1002199C
NO_TLS_PATCHES = [
    (0x1001A3A0, ADD_R0_R5_16, b_short(0x1001A3A0, 0x1001A4C0) + b"\x00\xbf",
     "tls_connect: skip SSL setup/handshake -> b <return 0>; nop"),
    (0x1001A0CC, ADD_R0_R4_16 + bl(0x1001A0D0, SSL_READ), addw(0, 4, 0x168) + bl(0x1001A0D0, NET_RECV),
     "mqtt read: ssl_read(&n->ssl) -> net_recv(&n->fd)"),
    (0x1001A168, ADD_R0_R4_16 + bl(0x1001A16C, SSL_WRITE), addw(0, 4, 0x168) + bl(0x1001A16C, NET_SEND),
     "mqtt write: ssl_write(&n->ssl) -> net_send(&n->fd)"),
]

def ldr_lit(rt, src, lit):
    """Encode 16-bit Thumb LDR Rt,[PC,#imm] (T1) loading the word at lit."""
    off = lit - ((src + 4) & ~3)
    assert 0 <= off <= 1020 and off % 4 == 0
    return struct.pack("<H", 0x4800 | (rt << 8) | (off // 4))


def str_sp(rt, imm):
    """Encode 16-bit Thumb STR Rt,[SP,#imm] (T2)."""
    assert 0 <= imm <= 1020 and imm % 4 == 0
    return struct.pack("<H", 0x9000 | (rt << 8) | (imm // 4))


LIT_DEVID, LIT_AES_KEY, LIT_AES_IV = 0x10013A58, 0x10013A74, 0x10013A7C
USER_SLOT, USER_ORIG = 0x1001A5FC, b"mtFreeRtosTaskLogE: failed! ssl_init returned %d\n\x00"
PASS_SLOT, PASS_ORIG = 0x1001A630, b"mtFreeRtosTaskLogE: failed! ssl_client_ext_init returned %d \n\x00"


def shared_login_patches(img_has_pw_patch):
    return [
        (LIT_AES_IV, struct.pack("<I", 0x100084A0), struct.pack("<I", USER_SLOT),
         "literal 0x10013a7c: AES IV ptr -> shared username string"),
        (LIT_AES_KEY, struct.pack("<I", 0x10008490), struct.pack("<I", PASS_SLOT),
         "literal 0x10013a74: AES key ptr -> shared password string"),
        (0x1001376E, bl(0x1001376E, 0x100169B6), b"\x00\x20\x00\xbf",
         "mqtt_task_main: skip aes_cbc_encrypt (would overwrite IV = username buffer)"),
        (0x100136F8, ldr_lit(0, 0x100136F8, LIT_DEVID), ldr_lit(0, 0x100136F8, LIT_AES_IV),
         "mqtt_task_main: username = device id -> shared username"),
        (0x10013786, b"\x06\xa8" + str_sp(0, 0x94) + b"\x10\x20",
         ldr_lit(0, 0x10013786, LIT_AES_KEY) + str_sp(0, 0x8C) + b"\x00\x20",
         "mqtt_task_main: password = &aes_out (lenstring len 16) -> shared password (cstring, len 0)"),
    ]


def put_cred(img, slot, orig, value, what):
    o = off(slot)
    assert bytes(img[o:o + len(orig)]) == orig, f"unexpected bytes at {slot:#x}"
    v = value.encode()
    img[o:o + len(orig)] = v + b"\x00" * (len(orig) - len(v))
    print(f"patched {what} string @ {slot:#x} ({len(v)} chars)")


BROKER_ADDR = 0x10008430
BROKER_ORIG = b"new-broker.eufylife.com\x00"  # 24-byte slot -> max 23 chars
HOST_RE = re.compile(r"^(?=.{1,23}$)([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$")


def validate_broker(host):
    if len(host) > len(BROKER_ORIG) - 1:
        raise ValueError(f"must be <= {len(BROKER_ORIG) - 1} characters (got {len(host)})")
    try:
        ip = ipaddress.IPv4Address(host)
    except ipaddress.AddressValueError:
        if not HOST_RE.match(host) or host.replace(".", "").isdigit():
            raise ValueError("not a valid hostname or IPv4 address")
        return
    if ip.is_unspecified or ip.is_multicast or str(ip) == "255.255.255.255":
        raise ValueError("must be a usable unicast IPv4 address")
    if str(ip) == "10.0.0.1":
        raise ValueError("the firmware refuses to connect if the broker resolves to 10.0.0.1")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--broker", required=True,
                    help="broker DNS record or IPv4 (<=23 chars) that replaces new-broker.eufylife.com")
    ap.add_argument("--no-tls", action="store_true", help="plain MQTT (no TLS, no certificate needed)")
    ap.add_argument("--port", type=int, default=None, help="broker TCP port (default 443, or 1883 with --no-tls)")
    ap.add_argument("--mqtt-user", help="shared MQTT username for all plugs (<=48 printable chars, no %%)")
    ap.add_argument("--mqtt-pass", help="shared MQTT password for all plugs (<=60 printable chars, no %%)")
    ap.add_argument("--src", default=SRC, help="stock v1.4.1 image (default: firmware/Eufy_T1203_V1.4.1_OTA_MP.bin)")
    ap.add_argument("-o", "--out", default=os.path.normpath(os.path.join(FW_DIR, "Eufy_T1203_V1.4.1_local.bin")))
    a = ap.parse_args()
    try:
        validate_broker(a.broker)
    except ValueError as ex:
        ap.error(f"--broker {ex}")
    if bool(a.mqtt_user) != bool(a.mqtt_pass):
        ap.error("--mqtt-user and --mqtt-pass must be given together")
    for val, mx, name in ((a.mqtt_user, len(USER_ORIG) - 1, "--mqtt-user"), (a.mqtt_pass, len(PASS_ORIG) - 1, "--mqtt-pass")):
        if val is not None and (not 1 <= len(val) <= mx or "%" in val or not all(32 < ord(c) < 127 for c in val)):
            ap.error(f"{name} must be 1..{mx} printable non-space ASCII chars without '%'")
    if a.port is None:
        a.port = 1883 if a.no_tls else 443
    if not 1 <= a.port <= 65535:
        ap.error("--port must be 1..65535")

    if not os.path.exists(a.src):
        sys.exit(f"stock image not found: {a.src}\ndownload it first:\n  curl -o {a.src} {SRC_URL}")
    img = bytearray(open(a.src, "rb").read())
    if hashlib.md5(img).hexdigest() != SRC_MD5:
        sys.exit(f"{a.src} is not the stock T1203 v1.4.1 image (MD5 must be {SRC_MD5})")
    assert sum(img[:-4]) & 0xFFFFFFFF == struct.unpack_from("<I", img, len(img) - 4)[0], "source checksum bad"

    login = shared_login_patches(True) if a.mqtt_user else [MQTT_PW_PATCH]
    for addr, old, new, desc in TLS_PATCHES + login + (NO_TLS_PATCHES if a.no_tls else []):
        o = off(addr)
        assert bytes(img[o:o + len(old)]) == old, f"unexpected bytes at {addr:#x}"
        img[o:o + len(new)] = new
        print(f"patched {addr:#x}: {old.hex()} -> {new.hex()}  {desc}")

    if a.mqtt_user:
        put_cred(img, USER_SLOT, USER_ORIG, a.mqtt_user, "MQTT username")
        put_cred(img, PASS_SLOT, PASS_ORIG, a.mqtt_pass, "MQTT password")

    o = off(PORT_ADDR)
    assert bytes(img[o:o + 4]) == movw(2, 443), "unexpected bytes at port movw"
    if a.port != 443:
        img[o:o + 4] = movw(2, a.port)
        print(f"patched {PORT_ADDR:#x}: movw r2,#443 -> movw r2,#{a.port}  {movw(2, 443).hex()} -> {movw(2, a.port).hex()}")

    o = off(BROKER_ADDR)
    assert bytes(img[o:o + len(BROKER_ORIG)]) == BROKER_ORIG, "unexpected broker string"
    b = a.broker.encode()
    img[o:o + len(BROKER_ORIG)] = b + b"\x00" * (len(BROKER_ORIG) - len(b))
    print(f"patched broker host @ {BROKER_ADDR:#x}: new-broker.eufylife.com -> {a.broker}")

    if os.path.abspath(a.out) == os.path.abspath(a.src):
        sys.exit("refusing to overwrite the stock image")

    struct.pack_into("<I", img, len(img) - 4, sum(img[:-4]) & 0xFFFFFFFF)
    open(a.out, "wb").write(img)
    print(f"wrote {a.out} ({len(img)} bytes), checksum {struct.unpack_from('<I', img, len(img)-4)[0]:#010x}")


if __name__ == "__main__":
    main()
