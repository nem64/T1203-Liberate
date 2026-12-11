#!/usr/bin/env python3
"""Interactive T1203-Liberate setup: add plugs, flash them, control them.

usage: .venv/bin/python tools/liberate.py

Settings (broker, MQTT login, Wi-Fi name) are kept in tools/liberate.json.
"""
from __future__ import annotations

import getpass
import hashlib
import ipaddress
import json
import os
import secrets
import socket
import string
import subprocess
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import eufy_plug as e
import patch_fw

HERE = os.path.dirname(os.path.abspath(__file__))
SETTINGS = os.path.join(HERE, "liberate.json")
FW_DIR = os.path.normpath(os.path.join(HERE, os.pardir, "firmware"))
STOCK = os.path.join(FW_DIR, "Eufy_T1203_V1.4.1_OTA_MP.bin")
BUILT = os.path.join(FW_DIR, "Eufy_T1203_V1.4.1_liberated.bin")


# ------------------------------------------------------------------ helpers --
def ask(prompt: str, default: str | None = None) -> str:
    suffix = f" [{default}]" if default else ""
    while True:
        v = input(f"{prompt}{suffix}: ").strip()
        if v or default is not None:
            return v or default
        print("  (required)")


def yes(prompt: str, default: bool = False) -> bool:
    v = input(f"{prompt} [{'Y/n' if default else 'y/N'}]: ").strip().lower()
    return default if not v else v.startswith("y")


def pause(msg: str) -> None:
    input(f"{msg}\n  Press Enter to continue... ")


def run_tool(script: str, *args: str) -> bool:
    return subprocess.call([sys.executable, os.path.join(HERE, script), *args]) == 0


def load_settings() -> dict | None:
    if os.path.exists(SETTINGS):
        with open(SETTINGS) as f:
            return json.load(f)
    return None


def save_settings(s: dict) -> None:
    with open(SETTINGS, "w") as f:
        json.dump(s, f, indent=2)
    os.chmod(SETTINGS, 0o600)


def valid_cred(v: str, maxlen: int) -> bool:
    return 1 <= len(v) <= maxlen and "%" not in v and all(32 < ord(c) < 127 for c in v)


def show_login(s: dict) -> None:
    print("\nThe plugs log in to your MQTT broker with this login. With the Mosquitto add-on,")
    print("add it under the add-on's Configuration -> logins (or create a Home Assistant user")
    print("with the same name and password), then restart the add-on:\n")
    print("  logins:")
    print(f"    - username: {s['mqtt_user']}")
    print(f"      password: {s['mqtt_pass']}\n")


def plug_status(cfg: dict) -> str:
    if not cfg.get("host"):
        return "no IP saved"
    try:
        with e.Plug(cfg["host"], cfg["keycode"], timeout=3) as p:
            return "on" if p.is_on() else "off"
    except OSError:
        return "unreachable"
    except Exception as ex:  # noqa: BLE001
        return f"error ({ex})"


def pick_plug(plugs: dict) -> str | None:
    names = list(plugs)
    if not names:
        print("No plugs yet. Add one first.")
        return None
    for i, n in enumerate(names, 1):
        print(f"  {i}) {n}  {plugs[n].get('host') or ''}")
    v = input("Plug number (Enter to cancel): ").strip()
    if v.isdigit() and 1 <= int(v) <= len(names):
        return names[int(v) - 1]
    return None


# ----------------------------------------------------------------- settings --
def setup_settings(old: dict | None = None) -> dict:
    old = old or {}
    print("\n== Settings ==")
    while True:
        broker = ask("MQTT broker IP address or hostname (your Home Assistant / Mosquitto host)",
                     old.get("broker"))
        try:
            patch_fw.validate_broker(broker)
            break
        except ValueError as ex:
            print(f"  {ex}")
    tls = yes("Use TLS? (No = plain MQTT on 1883, the usual choice for a LAN broker)", old.get("tls", False))
    port = int(ask("Broker port", str(old.get("port") or (443 if tls else 1883))))
    user = old.get("mqtt_user") or "eufy-plugs"
    while True:
        user = ask("MQTT username shared by all plugs", user)
        if valid_cred(user, len(patch_fw.USER_ORIG) - 1):
            break
        print("  printable ASCII, no spaces or %, max 48 characters")
    pw = old.get("mqtt_pass")
    if not pw or yes("Generate a new MQTT password?", not pw):
        pw = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(24))
    ssid = ask("2.4 GHz Wi-Fi network the plugs should join", old.get("ssid"))
    s = {"broker": broker, "tls": tls, "port": port, "mqtt_user": user, "mqtt_pass": pw, "ssid": ssid}
    save_settings(s)
    print(f"Saved to {SETTINGS}")
    show_login(s)
    return s


# ---------------------------------------------------------------- add plug --
def find_plug_ip(known_hosts: set[str]) -> str | None:
    print("\nFind the plug's IP address in your router's DHCP leases (its MAC starts with 58:b3:fc),")
    print("or let this script scan a subnet for eufy plugs.")
    v = ask("Plug IP, or a subnet to scan like 192.168.1.0/24")
    if "/" not in v:
        return v
    try:
        hosts = [str(h) for h in ipaddress.ip_network(v, strict=False).hosts()]
    except ValueError:
        print("  not a valid subnet")
        return None

    def probe(ip: str) -> str | None:
        try:
            socket.create_connection((ip, e.CONTROL_PORT), timeout=0.7).close()
            return ip
        except OSError:
            return None

    print(f"  scanning {len(hosts)} addresses...")
    with ThreadPoolExecutor(64) as pool:
        found = [ip for ip in pool.map(probe, hosts) if ip]
    new = [ip for ip in found if ip not in known_hosts]
    print(f"  eufy plugs found: {', '.join(found) or 'none'}")
    if len(new) == 1:
        print(f"  new plug: {new[0]}")
        return new[0]
    if new:
        return ask("Several new plugs answered; which IP is this one?", new[0])
    print("  no new plug found (it can take a minute to join Wi-Fi)")
    return None


def add_plug(s: dict) -> None:
    print("\n== Add a new plug ==")
    print("1. Plug it in and hold its button for about 5 seconds to enter setup mode.")
    print("2. On this computer, join the Wi-Fi network named 'eufy Smart Plug_XXXX'.")
    pause("")
    plugs = e.load_config()
    name = ask("Name for this plug (e.g. kitchen)")
    if name in plugs and not yes(f"'{name}' already exists. Replace it?"):
        return
    ssid = ask("Wi-Fi network for the plug (2.4 GHz)", s["ssid"])
    pw = getpass.getpass(f"Password for '{ssid}' (not stored): ")
    while True:
        try:
            info = e.provision(ssid, pw, name)
            break
        except (RuntimeError, OSError) as ex:
            print(f"  failed: {ex}")
            if not yes("Retry? (check you're still on the plug's network)", True):
                return
    print(f"Plug accepted the Wi-Fi details. Local key {info['keycode']} saved.")
    pause("\nNow reconnect this computer to your normal network.")

    known = {c.get("host") for n, c in e.load_config().items() if n != name}
    while True:
        ip = find_plug_ip(known)
        if ip:
            cfg = e.load_config()
            cfg[name]["host"] = ip
            e.save_config(cfg)
            st = plug_status(cfg[name])
            print(f"  {name} @ {ip}: {st}")
            if st in ("on", "off"):
                break
        if not yes("Try again?", True):
            return
    if yes(f"\nConvert '{name}' to local firmware now?", True):
        convert(s, name)


# ------------------------------------------------------------------- flash --
def ensure_stock() -> bool:
    def md5_ok() -> bool:
        with open(STOCK, "rb") as f:
            return hashlib.md5(f.read()).hexdigest() == patch_fw.SRC_MD5

    if os.path.exists(STOCK) and md5_ok():
        return True
    print("eufy's stock v1.4.1 firmware is needed (it isn't included in this repo).")
    if not yes(f"Download it from eufy's update server?\n  {patch_fw.SRC_URL}\n", True):
        return False
    os.makedirs(FW_DIR, exist_ok=True)
    urllib.request.urlretrieve(patch_fw.SRC_URL, STOCK)
    if not md5_ok():
        os.remove(STOCK)
        print("Download doesn't match the expected MD5; removed it.")
        return False
    print("Downloaded and verified.")
    return True


def build(s: dict) -> bool:
    args = ["--broker", s["broker"], "--port", str(s["port"]), "--mqtt-user", s["mqtt_user"],
            "--mqtt-pass", s["mqtt_pass"], "--src", STOCK, "-o", BUILT]
    if not s["tls"]:
        args.insert(2, "--no-tls")
    r = subprocess.run([sys.executable, os.path.join(HERE, "patch_fw.py"), *args],
                       capture_output=True, text=True)
    if r.returncode:
        print(r.stdout + r.stderr)
        return False
    return True


def flash(name: str, image: str, what: str) -> bool:
    cfg = e.load_config().get(name, {})
    st = plug_status(cfg)
    if st not in ("on", "off"):
        print(f"'{name}' is {st}; it must be reachable on the LAN to flash it.")
        return False
    if not yes(f"Flash {what} to '{name}' ({cfg['host']})?"):
        return False
    print("Dry run (write + verify the first chunk, then abort)...")
    if not run_tool("eufy_ota.py", name, image, "--dry-run"):
        print("Dry run failed; nothing was changed.")
        return False
    print("Flashing (every chunk is verified)...")
    if run_tool("eufy_ota.py", name, image):
        print(f"Done. '{name}' reboots into the new firmware in about 20 seconds.")
        return True
    print("Flashing failed. The plug keeps booting its current firmware; you can retry.")
    return False


def convert(s: dict, name: str | None = None) -> None:
    print("\n== Convert a plug to local firmware ==")
    name = name or pick_plug(e.load_config())
    if not name or not ensure_stock() or not build(s):
        return
    mode = "TLS" if s["tls"] else "plain MQTT"
    print(f"Firmware built: broker {s['broker']}:{s['port']} ({mode}), login '{s['mqtt_user']}'.")
    if flash(name, BUILT, "the local firmware"):
        print("Once it's back up it connects to your broker and shows up in Home Assistant")
        print("(Settings -> Devices & services -> Discovered).")


def restore(_s: dict) -> None:
    print("\n== Restore eufy's stock firmware ==")
    name = pick_plug(e.load_config())
    if name and ensure_stock():
        flash(name, STOCK, "eufy's stock firmware")


# ----------------------------------------------------------------- control --
def control(_s: dict) -> None:
    name = pick_plug(e.load_config())
    if not name:
        return
    cfg = e.load_config()[name]
    act = ask("on / off / toggle", "toggle").lower()
    try:
        with e.Plug(cfg["host"], cfg["keycode"]) as p:
            on = {"on": True, "off": False}.get(act, None)
            p.set_power((not p.is_on()) if on is None else on)
    except OSError as ex:
        print(f"  failed: {ex}")
        return
    print(f"  {name}: {plug_status(cfg)}")


# -------------------------------------------------------------------- main --
def main() -> None:
    print("T1203-Liberate: cloud-free eufy T1203 plugs for Home Assistant")
    s = load_settings() or setup_settings()
    actions = {"a": ("add a new plug", add_plug), "c": ("convert (flash) a plug", convert),
               "p": ("switch a plug on/off", control), "r": ("restore stock firmware", restore),
               "l": ("show the MQTT login", show_login), "s": ("change settings", None),
               "q": ("quit", None)}
    while True:
        plugs = e.load_config()
        print("\nPlugs:" if plugs else "\nNo plugs yet.")
        with ThreadPoolExecutor(8) as pool:
            for n, st in zip(plugs, pool.map(plug_status, plugs.values())):
                print(f"  {n:<14} {plugs[n].get('host') or '-':<16} {st}")
        print("\n" + "   ".join(f"[{k}] {v[0]}" for k, v in actions.items()))
        k = input("> ").strip().lower()[:1]
        if k == "q":
            return
        if k == "s":
            s = setup_settings(s)
        elif k in actions:
            try:
                actions[k][1](s)
            except KeyboardInterrupt:
                print("\n(cancelled)")


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print()
