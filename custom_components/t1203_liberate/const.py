"""Constants for T1203-Liberate."""
DOMAIN = "t1203_liberate"
MANUFACTURER = "eufy"

SIGNAL_NEW_DEVICE = f"{DOMAIN}_new_device"
SIGNAL_DEVICE_UPDATE = f"{DOMAIN}_update_{{}}"  # .format(device_id)

SUB_PUH = "DEVICE/+/+/PUH_MESSAGE"
SUB_WILL = "DEVICE/+/+/WILL"
SUB_DEV_CMD = "DEVICE/+/+/DEV_CMD"

TIME_SYNC_MIN_INTERVAL = 60  # seconds between clock syncs per plug
STATUS_POLL_INTERVAL = 30  # seconds; plugs only push status on relay changes, not on power changes
