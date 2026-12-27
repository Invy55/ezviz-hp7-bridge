#!/usr/bin/env python3
"""Reboot the outdoor doorbell. LAN only.

Sends the same command as the iVMS app's Remote Config -> Maintenance -> Reboot, over the
doorbell's local port 8000. Only the doorbell reboots, not the indoor screen.

- dry run (default): logs in and does one cheap read to prove the device is reachable and the
  code is right, then stops. Nothing changes on the device.
- --yes: sends the reboot. The device is offline for about 60 s.
- result: the device often drops the connection while rebooting instead of replying, so that
  counts as success. A reply that says no, or a failure before the command was sent, is an error.

usage: reboot.py [--yes]
env: DOORBELL_HOST, DOORBELL_SERIAL, DOORBELL_PASS or DOORBELL_PASS_FILE, LOCAL_IP
"""
import argparse
import sys

from ezcommon import HOST, SERIAL, client
from pyezvizapi.streaming.local.hcnetsdk.api import HcNetSdkCommandPortControlTemplate

REBOOT_CMD = 0x30900             # device command id for "reboot"
STATUS_OK = 1                    # reply status the device uses for "done"

ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
ap.add_argument("--yes", action="store_true", help="really reboot, without it this is a dry run")
a = ap.parse_args()

cli = client()
try:
    cli.compression_config(1)    # cheap read: proves the device is reachable and the code is right
except Exception as e:
    sys.exit(f"ERR: Can't read from the doorbell ({type(e).__name__}: {e}). Check README.md for more info.")
print(f"reachable, logged in ({SERIAL} @ {HOST}).")
if not a.yes:
    print(f"DRY RUN - not rebooting. Re-run with --yes to send the reboot (command {REBOOT_CMD:#x}).")
    sys.exit(0)

print(f"sending reboot (command {REBOOT_CMD:#x})...")
sent = False


def mark_sent():
    """Called by pyezvizapi once the command is on the wire."""
    global sent
    sent = True


try:
    r = cli.execute_template(HcNetSdkCommandPortControlTemplate(command_id=REBOOT_CMD, name="reboot"),
                             ack_timeout=3.0, on_sent=mark_sent)
except Exception as e:
    if not sent:                 # login or connect failed, the device never got it
        sys.exit(f"ERR: Reboot not sent ({type(e).__name__}: {e}). Check README.md for more info.")
    print(f"sent, no reply ({type(e).__name__}) - expected, the device drops the connection as it reboots.")
    sys.exit(0)
status = r.response.header.field_8
if status != STATUS_OK:
    sys.exit(f"ERR: Reboot refused by the device (status {status}). Check README.md for more info.")
print("reboot accepted, the device is offline for about 60 s.")
