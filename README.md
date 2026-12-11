# T1203-Liberate

Cloud-free eufy **T1203** smart plugs in **Home Assistant**. A small patch to eufy's own
firmware points the plug at your MQTT broker. The `t1203_liberate` integration then stands in
for the eufy cloud, with push updates.

> [!WARNING]
> Flashing modified firmware can brick a plug. Use this only on plugs you own. This
> project is not affiliated with eufy or Anker. You can go back by flashing the stock image.

## Setup

You need HA with MQTT (for example, the Mosquitto add-on) and Python 3.9+ on a computer
on the same network.

```bash
python3 -m venv .venv && .venv/bin/pip install -r tools/requirements.txt
.venv/bin/python tools/liberate.py
```

`liberate.py` walks you through everything below:
- settings and the MQTT login
- adding a plug
- downloading and patching the firmware
- flashing, with a dry run first

Steps 1–3 below do the same by hand.

**1. Get the plug on Wi-Fi without the app.** Hold the button for 5 s, join the plug's
`eufy Smart Plug_XXXX` hotspot, then run:

```bash
.venv/bin/python tools/eufy_plug.py provision --ssid "<2.4 GHz SSID>" --name kitchen
.venv/bin/python tools/eufy_plug.py status --name kitchen --host <plug-ip>   # MAC 58:b3:fc:…
```

**2. Build the firmware.** Download eufy's stock v1.4.1 image (not redistributed here),
then patch it:

```bash
curl -o firmware/Eufy_T1203_V1.4.1_OTA_MP.bin \
  https://d3pkbgk01oouhl.cloudfront.net/upgrade/prod/1596175979243077_Eufy_T1203_V1.4.1_OTA_MP.bin
python3 tools/patch_fw.py --broker 192.168.1.10 --no-tls \
  --mqtt-user eufy-plugs --mqtt-pass '<password>' -o firmware/local.bin
```

- `--broker` takes an IPv4 address or a hostname of up to 23 characters.
- `--no-tls` switches to plain MQTT on port 1883 (change it with `--port`).
- Without `--mqtt-user` and `--mqtt-pass`, each plug logs in with its device ID as both
  username and password.

**3. Flash it over the LAN** with the dry run first. Every chunk is read back and verified.

```bash
.venv/bin/python tools/eufy_ota.py kitchen firmware/local.bin --dry-run
.venv/bin/python tools/eufy_ota.py kitchen firmware/local.bin
```

**4. Add the login to your broker.** Use a Mosquitto add-on `logins` entry, or an HA user
set to local network only.

**5. Install the integration.** In HA 2026.11 or later, use Settings → Marketplace →
*Add from link* with this repo's URL. Otherwise, copy `custom_components/t1203_liberate/` to
`/config/custom_components/` and restart HA. Then accept the **Discovered: T1203-Liberate** card.

Each plug gets:
- **Switch:** live relay state, including button presses.
- **Power (W):** refreshed every 30 s.
- **Energy (kWh):** from the plug's own meter, ready for the Energy dashboard.
- **Wi-Fi signal** and availability.

## Notes

- Keep the plugs on an isolated network. Their LAN control and update port (TCP 55556)
  stays open, and `--no-tls` MQTT is unencrypted.
- Every relay change writes to the plug's flash, so avoid automations that toggle rapidly.
- Only the T1203 with firmware v1.4.1 is supported. `patch_fw.py` refuses any other image.

Released into the public domain under the Unlicense. eufy is a trademark of Anker Innovations.
