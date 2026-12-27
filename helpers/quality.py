#!/usr/bin/env python3
"""Show or change the doorbell's video quality settings. LAN only.

The doorbell sends two video streams: main (full resolution, for recording) and sub (720p, light,
for detection and previews). Their settings live in one 116-byte block on the device, the
compression config (NET_DVR_COMPRESSIONCFG_V30 in Hikvision's SDK), read and written over port 8000.

- resolution, fps, bitrate: picture size, pictures per second, and the max data rate in kbit/s.
- bitrate type: variable (uses less when the scene is still) or constant (always the max).
- iframe: how often a full picture is sent, in pictures. The others only carry changes, so a
  viewer has to wait for the next full one before it can show anything.
- profile: which H.264 feature set is used, higher compresses better but needs a stronger decoder.

Every write saves a backup of the whole block first (to $BACKUP_DIR, default /data, the
container's own volume), changes only the fields asked for, and reads the block back to check
the device took it.
Allowed values come from the device's own ability report, see ABILITY below.

usage:
  quality.py show
  quality.py set main|sub [--resolution R] [--fps N] [--bitrate KBPS] [--bitrate-type variable|constant]
                          [--quality Q] [--iframe N] [--profile low|medium|high] [--encoding h264]
                          [--dry-run]
  quality.py restore <backup.bin>
"""
import argparse
import os
import sys
import time

from ezcommon import client

SET_CMD = 0x110041                  # device command id for "write compression config"
CFG_SIZE = 116                      # whole block: a 4-byte size field, then main's part, then sub's
BLOCK = {"main": 4, "sub": 88}      # where each stream's part starts inside the block
BACKUP_DIR = os.environ.get("BACKUP_DIR", "/data")
# where each field sits inside a stream's part (NET_DVR_COMPRESSION_INFO_V30), all big-endian
O_TYPE, O_RES, O_BTYPE, O_QUAL, O_KBPS, O_FPS, O_IFRAME, O_BP, O_VENC, O_AENC, O_PROF = 0, 1, 2, 3, 4, 8, 12, 14, 16, 17, 18

# the device stores most fields as codes, these tables map code -> human value, *_CODE the reverse
RES = {64: "3840x2160", 70: "2560x1440", 27: "1920x1080", 19: "1280x720"}
RES_ALIAS = {"4k": 64, "2160p": 64, "3840x2160": 64, "1440p": 70, "2560x1440": 70,
             "1080p": 27, "1920x1080": 27, "720p": 19, "1280x720": 19}
FPS = {0: "full", 5: 1, 6: 2, 7: 4, 8: 6, 9: 8, 10: 10, 11: 12, 14: 15, 12: 16, 15: 18, 13: 20, 16: 22}
FPS_CODE = {v: k for k, v in FPS.items()}
KBPS = {11: 256, 12: 320, 13: 384, 14: 448, 15: 512, 16: 640, 17: 768, 18: 896, 19: 1024, 20: 1280,
        21: 1536, 22: 1792, 23: 2048, 24: 3072, 25: 4096}
KBPS_CODE = {v: k for k, v in KBPS.items()}
QUAL = {0: "highest", 1: "higher", 2: "medium", 3: "low", 4: "lower", 5: "lowest"}
QUAL_CODE = {v: k for k, v in QUAL.items()}
BTYPE = {0: "variable", 1: "constant"}
BTYPE_CODE = {v: k for k, v in BTYPE.items()}
PROF = {0: "low", 1: "medium", 2: "high"}
PROF_CODE = {v: k for k, v in PROF.items()}
VENC = {1: "h264", 10: "h265"}
VENC_CODE = {v: k for k, v in VENC.items()}
AENC = {7: "AAC"}
BP = {0: "BBP", 1: "BP", 2: "P"}     # frame types used between full pictures, B = refers back and forward, P = back only
STYPE = {3: "video & audio"}

# from the device's ability report (cli.stream_details(1))
ABILITY = {
    "main": {"res": {64, 70, 27, 19}, "kbps": (256, 4096)},
    "sub": {"res": {19}, "kbps": (256, 1024)},
}


def is_cfg(raw):
    """True if raw has the right length and starts with its own size field, like every real block."""
    return len(raw) == CFG_SIZE and int.from_bytes(raw[:4], "big") == CFG_SIZE


def read_raw(cli):
    """Read the whole compression config block from the device, checking its size."""
    raw = bytes(cli.compression_config(1).raw)
    if not is_cfg(raw):
        sys.exit(f"ERR: Unexpected compression config size {len(raw)}. Check README.md for more info.")
    return raw


def decode(raw, stream):
    """Turn one stream's part of the block into readable settings."""
    b = BLOCK[stream]
    # reads an n-byte big-endian number at a field offset
    g = lambda off, n=1: int.from_bytes(raw[b + off:b + off + n], "big")
    return {
        "video_type": STYPE.get(g(O_TYPE), g(O_TYPE)),
        "resolution": RES.get(g(O_RES), g(O_RES)),
        "bitrate_type": BTYPE.get(g(O_BTYPE), g(O_BTYPE)),
        "quality": QUAL.get(g(O_QUAL), g(O_QUAL)),
        "max_bitrate_kbps": KBPS.get(g(O_KBPS, 4), f"code {g(O_KBPS, 4)}"),
        "fps": FPS.get(g(O_FPS, 4), f"code {g(O_FPS, 4)}"),
        "iframe_interval": g(O_IFRAME, 2),
        "frame_type": BP.get(g(O_BP), g(O_BP)),
        "video_encoding": VENC.get(g(O_VENC), g(O_VENC)),
        "audio_encoding": AENC.get(g(O_AENC), g(O_AENC)),
        "profile": PROF.get(g(O_PROF), g(O_PROF)),
    }


def show(raw):
    """Print the settings of both streams."""
    for s in ("main", "sub"):
        print(f"== {s.upper()} STREAM ==")
        for k, v in decode(raw, s).items():
            print(f"  {k:<17}: {v}")


def build(raw, a):
    """Return a copy of the block with only the fields asked for on the command line changed."""
    s = a.stream
    b, ab = BLOCK[s], ABILITY[s]
    if raw[b + O_RES] not in RES:
        sys.exit(f"ERR: {s} block @{b} doesn't look like a stream block. Check README.md for more info.")
    p = bytearray(raw)
    # writes val as an n-byte big-endian number at a field offset
    put = lambda off, val, n=1: p.__setitem__(slice(b + off, b + off + n), val.to_bytes(n, "big"))
    if a.resolution:
        code = RES_ALIAS.get(a.resolution.lower())
        if code not in ab["res"]:
            sys.exit(f"ERR: {s} resolution must be one of {[RES[c] for c in sorted(ab['res'])]}. Check README.md for more info.")
        put(O_RES, code)
    if a.fps is not None:
        key = "full" if a.fps == 0 else a.fps
        if key not in FPS_CODE:
            sys.exit(f"ERR: Fps must be one of {sorted(k for k in FPS_CODE if k != 'full')} (0 = full). Check README.md for more info.")
        put(O_FPS, FPS_CODE[key], 4)
    if a.bitrate is not None:
        lo, hi = ab["kbps"]
        if a.bitrate not in KBPS_CODE or not lo <= a.bitrate <= hi:
            sys.exit(f"ERR: {s} bitrate must be one of {[k for k in sorted(KBPS_CODE) if lo <= k <= hi]}. Check README.md for more info.")
        put(O_KBPS, KBPS_CODE[a.bitrate], 4)
    if a.bitrate_type:
        put(O_BTYPE, BTYPE_CODE[a.bitrate_type])
    if a.quality:
        put(O_QUAL, QUAL_CODE[a.quality])
    if a.iframe is not None:
        if not 1 <= a.iframe <= 400:
            sys.exit("ERR: Iframe interval must be 1..400. Check README.md for more info.")
        put(O_IFRAME, a.iframe, 2)
    if a.profile:
        put(O_PROF, PROF_CODE[a.profile])
    if a.encoding:
        put(O_VENC, VENC_CODE[a.encoding])
    return bytes(p)


def byte_diff(before, after):
    """List the bytes that differ, so the user sees exactly what will change."""
    return [(i, f"{before[i]:02x}->{after[i]:02x}") for i in range(CFG_SIZE) if before[i] != after[i]]


def write(cli, before, payload, label):
    """Back up the current block, send the new one, check it was applied, then show the result."""
    diff = byte_diff(before, payload)
    print("changed bytes (offset: old->new):", diff or "none")
    if not diff:
        return
    bk = os.path.join(BACKUP_DIR, f"quality_backup_{time.strftime('%Y%m%d_%H%M%S')}.bin")
    try:
        with open(bk, "wb") as f:
            f.write(before)
    except OSError as e:                    # no backup, no write
        sys.exit(f"ERR: Can't save the backup to {bk} ({e.strerror}), nothing was written: set BACKUP_DIR to a writable folder. Check README.md for more info.")
    print("backup saved:", bk)
    err = None
    try:
        # private pyezvizapi helper: sends the block, reads it back, raises if they differ
        cli._write_verified_config(SET_CMD, payload, lambda: cli.compression_config(1),
                                   "read-back mismatch", channel=1, name=label)
        print("write OK, read-back verified")
    except Exception as e:
        err = e
        print(f"ERR: Write failed: {type(e).__name__}: {e}. Check README.md for more info.", file=sys.stderr)
    show(read_raw(cli))                     # show what the device has now, even after a failure
    if err:
        sys.exit(1)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("show")
    st = sub.add_parser("set")
    st.add_argument("stream", choices=["main", "sub"])
    st.add_argument("--resolution", help="4k|1440p|1080p|720p (sub: 720p only)")
    st.add_argument("--fps", type=int, help="1,2,4,6,8,10,12,15,16,18,20,22 or 0 for full")
    st.add_argument("--bitrate", type=int, help="max bitrate kbps, e.g. 512, 768, 1024, 2048, 4096")
    st.add_argument("--bitrate-type", choices=list(BTYPE_CODE))
    st.add_argument("--quality", choices=list(QUAL_CODE))
    st.add_argument("--iframe", type=int, help="I-frame interval 1..400")
    st.add_argument("--profile", choices=list(PROF_CODE))
    st.add_argument("--encoding", choices=["h264"], help="the bridge only handles h264")
    st.add_argument("--dry-run", action="store_true")
    rs = sub.add_parser("restore")
    rs.add_argument("backup")
    a = ap.parse_args()

    cli = client()
    try:
        raw = read_raw(cli)
    except Exception as e:
        sys.exit(f"ERR: Can't read from the doorbell ({type(e).__name__}: {e}). Check README.md for more info.")
    if a.cmd == "show":
        show(raw)
    elif a.cmd == "set":
        payload = build(raw, a)
        if a.dry_run:
            print("dry run, changed bytes:", byte_diff(raw, payload) or "none")
            return
        write(cli, raw, payload, f"SET_COMPRESSION_CFG_V30 {a.stream}")
    else:
        try:
            with open(a.backup, "rb") as f:
                payload = f.read()
        except OSError as e:
            sys.exit(f"ERR: Can't read {a.backup} ({e.strerror}). Check README.md for more info.")
        if not is_cfg(payload):
            sys.exit("ERR: Backup is not a compression config saved by this tool. Check README.md for more info.")
        write(cli, raw, payload, "SET_COMPRESSION_CFG_V30 restore")


if __name__ == "__main__":
    main()
