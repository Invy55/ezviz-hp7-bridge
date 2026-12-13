#!/usr/bin/env python3
"""Print what the outdoor doorbell reports about itself. LAN only, read only.

Asks the doorbell over its local port 8000 for:
- device: name, model, firmware and hardware versions.
- network: the doorbell's management server and gateway, and its wifi state.
- capabilities: what the hardware supports (sd card, ptz, ...).
- clock: the doorbell's current date and time.
- streams: the main and sub video settings, decoded by quality.py.

It first does one read to check the device is reachable and the code is right, and stops with an
error if not. After that, a section the device doesn't support just prints "not available".

usage: info.py
env: DOORBELL_HOST, DOORBELL_SERIAL, DOORBELL_PASS or DOORBELL_PASS_FILE, LOCAL_IP
"""
import sys

from ezcommon import HOST, SERIAL, client
import quality  # reuse the compression-config reader and decoder


def section(title):
    """Print a section heading."""
    print(f"\n== {title} ==")


def try_show(label, fn, fields=()):
    """Call fn() and print the given fields of its result. An unsupported call prints a note instead."""
    try:
        obj = fn()
    except Exception as e:
        print(f"  {label}: not available ({type(e).__name__}: {e})")
        return None
    for f in fields:
        print(f"  {f:<22}: {getattr(obj, f, '?')}")   # ? = field missing from this pyezvizapi version
    return obj


def main():
    cli = client()
    print(f"target: {SERIAL} @ {HOST}  (port 8000, private protocol)")
    try:
        raw = quality.read_raw(cli)   # first read doubles as the reachability and code check
    except Exception as e:
        sys.exit(f"ERR: Can't read from the doorbell ({type(e).__name__}: {e}). Check README.md for more info.")

    section("Device")
    try_show("device_config_v40", cli.device_config_v40, [
        "device_name", "serial_number", "device_type_name", "device_type",
        "software_version", "software_build_date", "hardware_version",
        "channel_count", "ip_channel_count", "audio_count", "disk_count",
    ])

    section("Network")
    try_show("net_config_v30", cli.net_config_v30, [
        "manage_host_ip", "manage_host_port", "gateway_ip",
    ])
    try_show("wifi_connect_status", cli.wifi_connect_status, ["current_status", "error_code"])

    section("Capabilities")
    try_show("soft_hardware_ability", cli.soft_hardware_ability, [
        "max_preview_num", "ptz_support", "support_timing", "sd_num", "hard_disk_num",
    ])

    section("Clock")
    t = try_show("time_config", cli.time_config)
    if t is not None:
        print(f"  {t.year:04d}-{t.month:02d}-{t.day:02d} {t.hour:02d}:{t.minute:02d}:{t.second:02d}")

    section("Streams (compression config)")
    quality.show(raw)


if __name__ == "__main__":
    main()
