#!/usr/bin/env python3
"""Guided conversion of a stock eufy T1203 plug to local MQTT firmware.

usage: .venv/bin/python tools/liberate.py

Settings (broker, MQTT login, Wi-Fi name) are saved in tools/liberate.json.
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
STEPS = 4

TTY = sys.stdout.isatty()
BOLD, DIM, RESET = ("\033[1m", "\033[2m", "\033[0m") if TTY else ("", "", "")


class Abort(Exception):
    """Stop the wizard with a message."""


# ---------------------------------------------------------------------- ui --
def step(n: int, title: str) -> None:
    print(f"\n{BOLD}Step {n} of {STEPS} · {title}{RESET}")


def info(msg: str = "") -> None:
    print(f"  {msg}" if msg else "")


def ok(msg: str) -> None:
    print(f"  ✓ {msg}")


def ask(prompt: str, default: str | None = None) -> str:
    hint = f" {DIM}[{default}]{RESET}" if default else ""
    while True:
        v = input(f"  {prompt}{hint}: ").strip()
        if v or default is not None:
            return v or default
        info("(required)")


def yes(prompt: str, default: bool = True) -> bool:
    v = input(f"  {prompt} {DIM}[{'Y/n' if default else 'y/N'}]{RESET} ").strip().lower()
    return default if not v else v.startswith("y")


def wait(msg: str) -> None:
    input(f"  {msg} {DIM}(Enter){RESET} ")


def choose(prompt: str, options: list[str]) -> int:
    for i, o in enumerate(options, 1):
        info(f"{i}) {o}")
    while True:
        v = input(f"  {prompt}: ").strip()
        if v.isdigit() and 1 <= int(v) <= len(options):
            return int(v) - 1


# ---------------------------------------------------------------- settings --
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


def edit_settings(old: dict | None) -> dict:
    old = old or {}
    while True:
        broker = ask("MQTT broker IP or hostname", old.get("broker"))
        try:
            patch_fw.validate_broker(broker)
            break
        except ValueError as ex:
            info(str(ex))
    tls = yes("Use TLS? (most LAN brokers don't)", old.get("tls", False))
    port = int(ask("Broker port", str(old.get("port") or (443 if tls else 1883))))
    user = old.get("mqtt_user") or "eufy-plugs"
    while True:
        user = ask("MQTT username for the plugs", user)
        if valid_cred(user, len(patch_fw.USER_ORIG) - 1):
            break
        info("Use printable ASCII without spaces or %, up to 48 characters.")
    pw_max = len(patch_fw.PASS_ORIG) - 1
    keep = " (Enter keeps the current one)" if old.get("mqtt_pass") else " (Enter generates one)"
    while True:
        pw = getpass.getpass(f"  MQTT password{keep}: ").strip()
        if not pw:
            pw = old.get("mqtt_pass") or "".join(
                secrets.choice(string.ascii_letters + string.digits) for _ in range(24))
            break
        if valid_cred(pw, pw_max):
            break
        info(f"Use printable ASCII without spaces or %, up to {pw_max} characters.")
    ssid = ask("2.4 GHz Wi-Fi network for the plugs", old.get("ssid"))
    s = {"broker": broker, "tls": tls, "port": port, "mqtt_user": user, "mqtt_pass": pw, "ssid": ssid}
    save_settings(s)
    return s


def summary(s: dict) -> None:
    info(f"Broker  {s['broker']}:{s['port']} ({'TLS' if s['tls'] else 'plain MQTT'})")
    info(f"Login   {s['mqtt_user']}")
    info(f"Wi-Fi   {s['ssid']}")


def settings() -> dict:
    s = load_settings()
    print(f"\n{BOLD}Settings{RESET}")
    if s is None:
        info("First run: these are baked into the firmware of every plug you convert.")
        return edit_settings(None)
    summary(s)
    return s if yes("Use these?") else edit_settings(s)


# ------------------------------------------------------------- 1. Wi-Fi ---
def connect_wifi(s: dict) -> str:
    step(1, "Connect the plug to Wi-Fi")
    saved = e.load_config()
    if saved and yes("Use a plug this script has set up before?", False):
        names = list(saved)
        return names[choose("Plug", [f"{n}  {saved[n].get('host') or ''}" for n in names])]

    info("1. Plug it in and hold the button for about 5 seconds (setup mode).")
    info("2. Join the Wi-Fi network 'eufy Smart Plug_XXXX' on this computer.")
    wait("Ready?")
    name = ask("Name for this plug", "plug")
    if name in saved and not yes(f"'{name}' exists. Replace it?", False):
        raise Abort("cancelled")
    ssid = ask("Wi-Fi network for the plug", s["ssid"])
    pw = getpass.getpass(f"  Password for '{ssid}' (not saved): ")
    while True:
        try:
            e.provision(ssid, pw, name, verbose=False)
            break
        except (RuntimeError, OSError) as ex:
            info(f"No luck: {ex}")
            if not yes("Try again?"):
                raise Abort("plug not set up") from None
    ok("Plug accepted the Wi-Fi details")
    wait("Now rejoin your normal network.")
    return name


# ------------------------------------------------------------ 2. find IP --
def scan(subnet: str) -> list[str]:
    hosts = [str(h) for h in ipaddress.ip_network(subnet, strict=False).hosts()]

    def probe(ip: str) -> str | None:
        try:
            socket.create_connection((ip, e.CONTROL_PORT), timeout=0.7).close()
            return ip
        except OSError:
            return None

    with ThreadPoolExecutor(64) as pool:
        return [ip for ip in pool.map(probe, hosts) if ip]


def reachable(cfg: dict) -> bool:
    try:
        with e.Plug(cfg["host"], cfg["keycode"], timeout=3) as p:
            p.is_on()
        return True
    except Exception:  # noqa: BLE001
        return False


def find_plug(name: str) -> None:
    step(2, "Find the plug on your network")
    cfg = e.load_config()
    if cfg[name].get("host") and reachable(cfg[name]):
        ok(f"{name} is at {cfg[name]['host']}")
        return
    info("Enter its IP (router DHCP list, MAC starts with 58:b3:fc)")
    info("or a subnet to scan, like 192.168.1.0/24.")
    known = {c.get("host") for n, c in cfg.items() if n != name}
    while True:
        v = ask("IP or subnet")
        ip = v
        if "/" in v:
            try:
                found = [h for h in scan(v) if h not in known]
            except ValueError:
                info("That isn't a valid subnet.")
                continue
            if not found:
                info("No new plug found. It can take a minute to join Wi-Fi.")
                continue
            ip = found[0] if len(found) == 1 else found[choose("Several plugs answered", found)]
        cfg[name]["host"] = ip
        if reachable(cfg[name]):
            e.save_config(cfg)
            ok(f"{name} is at {ip}")
            return
        info(f"No plug answering at {ip}.")


# ---------------------------------------------------------- 3. firmware --
def build_firmware(s: dict) -> None:
    step(3, "Build the firmware")

    def stock_ok() -> bool:
        with open(STOCK, "rb") as f:
            return hashlib.md5(f.read()).hexdigest() == patch_fw.SRC_MD5

    if not (os.path.exists(STOCK) and stock_ok()):
        info("Downloading eufy's stock v1.4.1 firmware...")
        os.makedirs(FW_DIR, exist_ok=True)
        urllib.request.urlretrieve(patch_fw.SRC_URL, STOCK)
        if not stock_ok():
            os.remove(STOCK)
            raise Abort("the download doesn't match the expected MD5")
    ok("Stock firmware verified")

    args = ["--broker", s["broker"], "--port", str(s["port"]), "--mqtt-user", s["mqtt_user"],
            "--mqtt-pass", s["mqtt_pass"], "--src", STOCK, "-o", BUILT] + ([] if s["tls"] else ["--no-tls"])
    r = subprocess.run([sys.executable, os.path.join(HERE, "patch_fw.py"), *args], capture_output=True, text=True)
    if r.returncode:
        raise Abort("patching failed:\n" + r.stdout + r.stderr)
    ok(f"Patched for {s['broker']}:{s['port']}")


# ------------------------------------------------------------- 4. flash --
def ota(name: str, *extra: str) -> bool:
    r = subprocess.run([sys.executable, os.path.join(HERE, "eufy_ota.py"), name, BUILT, *extra],
                       capture_output=True, text=True)
    if r.returncode:
        info((r.stdout + r.stderr).strip().splitlines()[-1])
    return r.returncode == 0


def flash(name: str) -> None:
    step(4, "Flash")
    host = e.load_config()[name]["host"]
    if not yes(f"Flash {name} ({host})? Don't unplug it while flashing.", False):
        raise Abort("not flashed")
    if not ota(name, "--dry-run"):
        raise Abort("dry run failed; nothing was changed")
    ok("Dry run passed")
    info("Flashing, about a minute...")
    if not ota(name):
        raise Abort("flashing failed; the plug still boots its old firmware, so you can retry")
    ok("Flashed and verified. The plug restarts in about 20 seconds.")


def done(s: dict) -> None:
    print(f"\n{BOLD}Done{RESET}")
    info("Make sure your broker accepts this login (Mosquitto add-on: Configuration → logins):")
    info()
    info("logins:")
    info(f"  - username: {s['mqtt_user']}")
    info(f"    password: {s['mqtt_pass']}")
    info()
    info("Home Assistant then shows the plug under Settings → Devices & services.")


def main() -> None:
    print(f"{BOLD}T1203-Liberate{RESET} · stock eufy T1203 → local MQTT firmware")
    s = settings()
    name = connect_wifi(s)
    find_plug(name)
    build_firmware(s)
    flash(name)
    done(s)


if __name__ == "__main__":
    try:
        main()
    except Abort as ex:
        print(f"\n  Stopped: {ex}")
        sys.exit(1)
    except (KeyboardInterrupt, EOFError):
        print("\n  Cancelled.")
        sys.exit(1)
