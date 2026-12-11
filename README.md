# T1203-Liberate

Cloud-free eufy **T1203** smart plugs in **Home Assistant**. A small patch to eufy's own
firmware points the plug at your MQTT broker. The `t1203_liberate` integration then stands in
for the eufy cloud, with push updates.

> [!WARNING]
> Flashing modified firmware can brick a plug. Use this only on plugs you own. This
> project is not affiliated with eufy or Anker. You can go back by flashing the stock image.

## Setup

You need Home Assistant with MQTT (for example, the Mosquitto add-on), and a computer
with Wi-Fi and Python 3.9+ on the same network as the plugs.

**1. Convert each plug.** Run the setup script:

```bash
git clone https://github.com/nem64/T1203-Liberate.git && cd T1203-Liberate
python3 -m venv .venv && .venv/bin/pip install -r tools/requirements.txt
.venv/bin/python tools/liberate.py
```

On first run it asks for your broker address and an MQTT login. These are built into
the firmware of every plug you convert. Then it walks you through four steps:
1. Put the plug on your Wi-Fi without the eufy app. You hold the plug's button and join
   its setup network when the script tells you to.
2. Find the plug on your network.
3. Download eufy's stock firmware, then patch it.
4. Flash it over Wi-Fi. A dry run comes first, and every chunk is verified.

Run the script again for each further plug. It remembers your settings.

**2. Add the login to your broker.** The script shows it at the end. Add it to the
Mosquitto add-on's `logins`, or create a Home Assistant user with the same name and
password.

**3. Install the integration.** In Home Assistant 2026.11 or later, go to Settings →
Marketplace → *Add from link* and use this repo's URL. Otherwise, copy
`custom_components/t1203_liberate/` to `/config/custom_components/` and restart Home
Assistant. Converted plugs then appear as a **Discovered: T1203-Liberate** card.

Each plug gets:
- **Switch:** live relay state, including button presses.
- **Power (W):** refreshed every 30 s.
- **Energy (kWh):** from the plug's own meter, ready for the Energy dashboard.
- **Wi-Fi signal** and availability.

## Notes

- Keep the plugs on an isolated network. Their LAN control and update port (TCP 55556)
  stays open, and plain MQTT is unencrypted.
- Every relay change writes to the plug's flash, so avoid automations that toggle rapidly.
- Only the T1203 is supported. The patches are made to eufy's last firmware, v1.4.1.
- To go back to stock firmware, run
  `.venv/bin/python tools/eufy_ota.py <plug-name> firmware/Eufy_T1203_V1.4.1_OTA_MP.bin`.

Released into the public domain under the Unlicense. eufy is a trademark of Anker Innovations.
