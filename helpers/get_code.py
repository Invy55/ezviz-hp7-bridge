#!/usr/bin/env python3
"""Fetch the doorbell's 6-char device code from your EZVIZ account. The ONLY tool that uses the cloud.

It logs in to EZVIZ's own API (apii<region>.ezvizlife.com) with your account, once, to get the code
the LAN tools need. Everything is asked in the terminal as it goes:

- password: your EZVIZ account password.
- login 2FA: only if your account has it on, a one-time code EZVIZ sends you by sms or e-mail.
- serial: without --serial, the devices on the account are listed and you pick one by number.
  The HP7's camera is listed as <indoor>-<outdoor>, two serials joined by a dash, and is suggested.
  EZVIZ is asked with that, the code is saved under the outdoor part, the serial the doorbell
  answers to on the LAN.
- device 2FA: EZVIZ always sends one more one-time code before giving out a device code.
- device code: the 6-char verification code on the device sticker. The doorbell uses it as its LAN
  password. Saved to --out, default /data/device_auth_codes.json in the container's own volume,
  which is where the bridge looks for it.

usage: get_code.py --account you@example.com [--region eu] [--serial <SERIAL>] [--out FILE]
"""
import argparse
import getpass
import json
import os
import re
import sys

from pylocalapi.client import EzvizClient
from pylocalapi.exceptions import EzvizAuthVerificationCode, PyEzvizError


def write_private(path, obj):
    """Write obj as json to path, mode 0600 even if the file already existed."""
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        try:
            os.fchmod(f.fileno(), 0o600)   # O_CREAT's mode only applies to new files
        except OSError:
            pass
        json.dump(obj, f, indent=2)


def redact(msg):
    """Cloud errors embed the raw JSON response: never let a device code or session id through."""
    return re.sub(r"""(['"](?:devAuthCode|sessionId|refreshSessionId)['"]\s*:\s*)(['"])[^'"]*\2""",
                  r"\1'<redacted>'", str(msg))


def ask(prompt, secret=False):
    """Ask in the terminal, exit with an error if there is none."""
    try:
        return (getpass.getpass(prompt) if secret else input(prompt)).strip()
    except EOFError:
        sys.exit("ERR: Can't ask without a terminal: run it with docker compose run or exec -it. Check README.md for more info.")


def ask_2fa(what):
    """Ask for a 2FA code until it's digits only, kept as a string so a leading 0 isn't lost."""
    while True:
        code = ask(f"{what} 2FA code EZVIZ just sent you: ")
        if code.isdigit():
            return code
        print("digits only, as received")


def load_secrets(path):
    """Read the json secrets file, checked before touching the cloud so a bad --out can't waste a 2FA."""
    try:
        with open(path) as f:
            data = json.loads(f.read() or "{}")
    except FileNotFoundError:
        data = {}
    except (OSError, ValueError) as e:  # never overwrite a file holding other codes
        sys.exit(f"ERR: Can't use {path} ({getattr(e, 'strerror', None) or 'not valid json'}), not touching it. Check README.md for more info.")
    if not isinstance(data, dict):
        sys.exit(f"ERR: {path} is not a get-code json file, not touching it. Check README.md for more info.")
    # a missing file is fine if its folder is writable, a read-only mount is not
    if not os.access(path if os.path.exists(path) else os.path.dirname(path) or ".", os.W_OK):
        sys.exit(f"ERR: {path} is not writable, the code could not be saved: point --out at a writable file. Check README.md for more info.")
    return data


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--account", required=True, help="EZVIZ account e-mail / username")
    ap.add_argument("--region", default="eu", help="region code (eu, us, ...) or full api host; default eu")
    ap.add_argument("--serial", help="device serial to fetch the code for, asked if not given")
    ap.add_argument("--out", default="/data/device_auth_codes.json",
                    help="JSON secrets file to write the code into (default /data/device_auth_codes.json)")
    a = ap.parse_args()

    out = os.path.expanduser(a.out)
    codes = load_secrets(out)
    client = EzvizClient(account=a.account, password=ask("EZVIZ password: ", secret=True), url=a.region)

    try:
        try:
            client.login()
        except EzvizAuthVerificationCode:   # 2fa on the account, ezviz just sent a code
            client.login(sms_code=ask_2fa("Login"))
    except PyEzvizError as e:
        sys.exit(f"ERR: Login failed: {redact(e)}. Check README.md for more info.")

    serial = a.serial
    if not serial:
        try:
            infos = client.get_device_infos()
        except PyEzvizError as e:
            sys.exit(f"ERR: Could not list devices: {redact(e)}. Check README.md for more info.")
        serials = list(infos)
        # the hp7 camera is the one listed as <indoor>-<outdoor>
        # suggest the first one with a dash, but let the user pick any number from the list
        suggested = next((i for i, sn in enumerate(serials, 1) if "-" in sn), None) 
        print("devices on the account:")
        for i, sn in enumerate(serials, 1):
            di = infos[sn]["deviceInfos"]
            print(f"  {i:>2}) {sn:28} {di.get('deviceType') or di.get('deviceCategory') or ''}  {di.get('name') or ''}")
        while True:
            pick = ask(f"Number of the doorbell [{suggested}]: " if suggested else "Number of the doorbell: ")
            if not pick and suggested:
                pick = str(suggested)
            if pick.isdigit() and 1 <= int(pick) <= len(serials):
                break
            print(f"a number from 1 to {len(serials)}")
        serial = serials[int(pick) - 1]

    try:
        try:
            code = client.get_cam_auth_code(serial)   # pylocalapi returns the devAuthCode string itself
        except EzvizAuthVerificationCode:     # always, ask ezviz to send the code
            sent = client.get_2fa_check_code("DEVICE_AUTH_CODE", username=a.account).get("contact") or {}
            print(f"code sent by {sent.get('type', '?')} to {sent.get('fuzzyContact', '?')}")
            # sender_type 3 = answering a 2FA
            code = client.get_cam_auth_code(serial, msg_auth_code=ask_2fa("Device"), sender_type=3)
    except PyEzvizError as e:
        sys.exit(f"ERR: Could not fetch device code: {redact(e)}. Check README.md for more info.")

    if not code or not isinstance(code, str):
        sys.exit("ERR: No devAuthCode in response. Check README.md for more info.")

    key = serial.rsplit("-", 1)[-1]           # <indoor>-<outdoor> -> outdoor, what the bridge connects to
    codes[key] = code
    try:
        write_private(out, codes)
    except OSError as e:
        sys.exit(f"ERR: Can't write {out} ({e.strerror}), the code was NOT saved: run it again. Check README.md for more info.")
    print(f"OK: device code saved to {out} under key {key!r}.")
    try:
        client.logout()                       # done with the cloud, end the session on EZVIZ's side
    except Exception:
        print("note: EZVIZ logout failed, the session will expire on its own.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
