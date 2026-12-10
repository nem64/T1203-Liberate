#!/usr/bin/env python3
"""Local (LAN-only) firmware update for eufy T12xx plugs over TCP 55556.

Protocol (from firmware v1.4.1, handler FUN_10016f44):
  LocalServerMessage {1 magicNum/seq, 2 localcode, 4 OtaPacketMessage}
  OtaPacketMessage   {1 type, 2 otaFileSize, 3 OtaUpdateDataMessage, 4 cause}
  OtaUpdateDataMessage {1 adr_offset, 2 packetLength, 3 data}
  types: 1 REQUEST -> 2 PERMIT (inactive slot erased)
         3 DATA (sequential offsets) -> 4 reply carrying a flash read-back of the chunk
         6 COMPLETE (bytes written == otaFileSize) -> 8 (signatures switched, reboot)
         5 ABORT, 7 FAILED{cause}
  The first chunk's bytes 8..15 must be one of 81958711 / 01958711 / 00000000 / FF*8.

usage: eufy_ota.py <name> <image.bin> [--dry-run] [--chunk 512]
"""
import argparse
import socket
import struct
import sys
import time

import eufy_plug as e

REQUEST, PERMIT, DATA, VERIFY, ABORT, COMPLETE, FAILED = 1, 2, 3, 4, 5, 6, 7


class Session:
    def __init__(self, host, code, timeout=15):
        self.s = socket.create_connection((host, e.CONTROL_PORT), timeout=timeout)
        self.code = code
        self.seq = 1

    def send(self, payload_fields: bytes, want=True):
        body = e.pb_int(1, self.seq) + e.pb_bytes(2, self.code) + payload_fields
        self.s.sendall(e.encrypt(body))
        if not want:
            return None
        buf = b""
        while True:
            chunk = self.s.recv(4096)
            if not chunk:
                raise ConnectionError("plug closed connection")
            buf += chunk
            if len(buf) >= 16:
                n = struct.unpack_from("<H", e.decrypt(buf[:16]))[0]
                need = ((n + 2 + 15) // 16) * 16
                if len(buf) >= need:
                    break
        msg = e.decode_framed(buf[:need])
        self.seq = (msg.get(1, [self.seq])[0] + 1) & 0xFFFFFFFF
        return msg

    def ping(self):
        return self.send(e.pb_bytes(3, e.pb_int(1, 0)))

    def ota(self, typ, size=None, offset=None, data=None, want=True):
        f = e.pb_int(1, typ)
        if size is not None:
            f += e.pb_int(2, size)
        if data is not None:
            f += e.pb_bytes(3, e.pb_int(1, offset) + e.pb_int(2, len(data)) + e.pb_bytes(3, data))
        r = self.send(e.pb_bytes(4, f), want)
        if r is None:
            return None
        o = e.pb_parse(r[4][0]) if 4 in r else {}
        if 3 in o:
            o[3] = e.pb_parse(o[3][0])
        return o

    def close(self):
        self.s.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("name")
    ap.add_argument("image")
    ap.add_argument("--chunk", type=int, default=512)
    ap.add_argument("--dry-run", action="store_true", help="REQUEST + first chunk + verify, then ABORT")
    a = ap.parse_args()

    cfg = e.load_config()[a.name]
    img = open(a.image, "rb").read()
    hdr_len, load = struct.unpack_from("<II", img, 0)
    assert img[8:16] == b"\xff" * 8, "first chunk bytes 8..15 must be blank signature"
    assert sum(img[:-4]) & 0xFFFFFFFF == struct.unpack_from("<I", img, len(img) - 4)[0], "image checksum mismatch"
    print(f"image {a.image}: {len(img)} bytes, img2 len {hdr_len:#x}, load {load:#x}, checksum OK")

    s = Session(cfg["host"], cfg["keycode"])
    s.ping()
    t0 = time.time()
    r = s.ota(REQUEST, size=len(img))
    if r.get(1) != [PERMIT]:
        sys.exit(f"REQUEST not permitted: {r}")
    print(f"PERMIT ({time.time()-t0:.1f}s, inactive slot erased)")

    off = 0
    last = time.time()
    while off < len(img):
        chunk = img[off:off + a.chunk]
        r = s.ota(DATA, offset=off, data=chunk)
        if r.get(1) != [VERIFY]:
            s.ota(ABORT, want=False)
            sys.exit(f"chunk @ {off:#x} rejected: {r}")
        back = r.get(3, {}).get(3, [b""])[0]
        if back != chunk:
            s.ota(ABORT, want=False)
            sys.exit(f"read-back mismatch @ {off:#x}")
        off += len(chunk)
        if a.dry_run:
            print(f"dry run: chunk @0 ({len(chunk)} B) written and read back OK; aborting")
            s.ota(ABORT, want=False)
            s.close()
            return
        if time.time() - last > 2 or off == len(img):
            print(f"  {off}/{len(img)} bytes ({100*off/len(img):.0f}%)", flush=True)
            last = time.time()

    r = s.ota(COMPLETE)
    print(f"COMPLETE -> {r}")
    s.close()
    if r.get(1) == [8]:
        print("plug accepted the image and switched boot slot; it will reboot")
    else:
        sys.exit("unexpected COMPLETE reply")


if __name__ == "__main__":
    main()
