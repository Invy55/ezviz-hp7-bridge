"""Device env + helpers shared by the bridge scripts and helpers/. LAN only.

env: DOORBELL_HOST, LOCAL_IP (default: the source ip routed to the device),
     DOORBELL_PASS (the 6-char code) or DOORBELL_PASS_FILE (default /data/device_auth_codes.json, where
     helper get-code saves it), DOORBELL_SERIAL (default: the only device in that file)
"""
import json
import os
import socket
import struct
import sys


def source_ip(host):
    """Get the default LOCAL_IP (no actual packet is sent)"""
    # https://stackoverflow.com/questions/166506/finding-local-ip-addresses-using-pythons-stdlib
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((host, 9))
        return s.getsockname()[0]
    except OSError as e:
        sys.exit(f"ERR: No LOCAL_IP set and no route to {host} ({e.strerror}): set LOCAL_IP to this machine's ip toward the doorbell. Check README.md for more info.")
    finally:
        s.close()


def only_serial(path):
    """Default DOORBELL_SERIAL: the one device get-code saved."""
    try:
        with open(path) as f:
            codes = json.load(f)
    except (OSError, ValueError):
        codes = None
    if isinstance(codes, dict) and len(codes) == 1:
        return next(iter(codes))
    sys.exit(f"ERR: No DOORBELL_SERIAL set and {path} doesn't hold exactly one device: run helper get-code or set DOORBELL_SERIAL. Check README.md for more info.")


HOST = os.environ.get("DOORBELL_HOST", "192.168.99.151")
PASS_FILE = os.environ.get("DOORBELL_PASS_FILE", "/data/device_auth_codes.json")   # /data = the container's own volume
SERIAL = os.environ.get("DOORBELL_SERIAL") or only_serial(PASS_FILE)
LOCAL_IP = os.environ.get("LOCAL_IP") or source_ip(HOST)
# header pull_es.py writes before every payload on its stdout, bridge.py reads it back to split the stream
# '>' = big-endian with no padding, so it's always 13 bytes on any cpu
# c = kind, 1 byte | 'V' video picture, 'A' audio frame
# Q = timestamp in ns, u64 - host monotonic clock, way past what 32 bits can hold
# I = payload length, u32 - a 4k keyframe can be hundreds of kb, too big for 16 bits
REC = struct.Struct(">cQI")


def load_code():
    """Gets the device code. Takes it from $DOORBELL_PASS, or helper get-code's JSON file $DOORBELL_PASS_FILE.
    Exits with what is missing if neither is there."""

    code = os.environ.get("DOORBELL_PASS")
    if code:
        return code.strip()
    path = PASS_FILE
    try:
        with open(path) as f:
            return json.load(f)[SERIAL]
    except OSError as e:
        sys.exit(f"ERR: No device code: can't read {path} ({e.strerror}). Check README.md for more info.")
    except (ValueError, TypeError):
        sys.exit(f"ERR: No device code: {path} is not get-code's json file. Check README.md for more info.")
    except KeyError:
        sys.exit(f"ERR: No device code for {SERIAL} in {path}: run helper get-code. Check README.md for more info.")


def client():
    """A logged-in pure-python LAN client for the outdoor station."""
    from pyezvizapi import HcNetSdkLanEndpoint, HcNetSdkPurePythonClient

    return HcNetSdkPurePythonClient(HcNetSdkLanEndpoint(serial=SERIAL, host=HOST),
                                    load_code(), username="admin", local_ip=LOCAL_IP)
