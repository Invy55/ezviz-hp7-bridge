#!/usr/bin/env python3
"""Doorbell live view as timestamped audio and video records on stdout, for bridge.py. LAN only.

bridge.py starts one of these per mount (main or sub) and reads its stdout. It uses pull.py to open the
live view and turn the device's frames into standard H.264 and AAC, then adds what pull.py
doesn't: a timestamp on every piece, so bridge.py can play video and audio in sync.

- access unit: one complete video picture, or one AAC audio frame - the unit a player shows or plays.
  A picture arrives in several pieces; all pieces sharing one RTP timestamp make one picture.
- timestamps: taken from the device's own clocks (video ticks 90000 times a second, audio 16000) rather
  than from when packets arrive, which jitters with the network. Each clock is mapped onto the host's
  CLOCK_MONOTONIC (a clock in ns that never jumps back) using the smallest delay seen recently, so the
  result is smooth and never ahead of real time.
- why not ffmpeg: an earlier version piped video and audio into ffmpeg as two separate inputs; ffmpeg
  timed each one on its own and the audio ended up seconds behind the video.

Output is a stream of records, each a 13-byte header + payload (the layout is REC in ezcommon.py):
- V: one H.264 video picture, as Annex-B
- A: one AAC frame with its ADTS header

usage: pull_es.py [main|sub]   (bridge.py passes the mount's stream, default main)
env: DOORBELL_HOST, DOORBELL_SERIAL, DOORBELL_PASS or DOORBELL_PASS_FILE, LOCAL_IP, NO_AUDIO (non-empty = no audio records)
"""
import os
import sys
import time

import pull as P  # device session + demux
from pylocalapi import local_stream as L
from pylocalapi.hcnetsdk import HcNetSdkLanEndpoint
from ezcommon import HOST, LOCAL_IP, REC, SERIAL, load_code

OUT = sys.stdout.buffer          # raw bytes stdout, records only, nothing else must write here. logs and errors go to stderr
WITH_AUDIO = not os.environ.get("NO_AUDIO")   # same test as bridge.py, empty = audio on
WINDOW_NS = 10_000_000_000       # every 10 s the anchor may rise again, to follow slow clock drift
RESYNC_NS = 3_000_000_000        # a timestamp jump or network stall bigger than this = re-anchor from scratch
JUMP_S = 1.0                     # a device clock step bigger than this is logged, normal steps are one frame


def note(msg):
    # timing diagnostics, stderr ends up in the bridge's log
    print(f"pull_es: {msg}", file=sys.stderr, flush=True)


def emit(kind, pts, payload):
    # write one record (REC header + payload), flushed so bridge.py gets it right away
    OUT.write(REC.pack(kind, pts, len(payload)))
    OUT.write(payload)
    OUT.flush()


class ClockMap:
    """Turns one of the device's clocks into host time in ns, one instance per track (video, audio).

    The device stamps every frame with its own clock, a 32-bit counter ticking `rate` times a second.
    Its start value is random and it says nothing about host time, so we measure the delay
    (arrival time - device time) and keep the smallest one seen, the frame that got here fastest.
    pts = device time + that smallest delay: it moves exactly like the device clock, so no network
    jitter, and it is never ahead of now."""

    def __init__(self, rate, label):
        self.rate = rate         # ticks per second, 90000 video, 16000 audio
        self.label = label       # e.g. "main audio", for the log
        self.ext = None          # device time in ticks since the first frame, unwrapped (the counter wraps)
        self.last_rtp = None     # previous raw counter value, to measure each step
        self.offset = None       # the anchor, smallest delay seen, ns
        self.win_min = None      # smallest delay inside the current window, ns
        self.win_end = 0         # when the current window ends, ns
        self.last_pts = 0        # previous result, to keep them strictly increasing

    def pts(self, rtp, now):
        # unwrap the 32-bit counter, each step read as signed so a wrap or a small step back stays small
        back = False             # the device clock stepped back more than JUMP_S
        if self.last_rtp is None:
            self.ext = 0
        else:
            d = (rtp - self.last_rtp) & 0xFFFFFFFF
            if d >= 0x80000000:
                d -= 0x100000000
            if abs(d) > JUMP_S * self.rate:
                note(f"{self.label}: device clock jumped {d / self.rate:+.3f}s")
                back = d < 0
            self.ext += d
        self.last_rtp = rtp
        t = self.ext * 1_000_000_000 // self.rate   # device time in ns
        delay = now - t                             # how long after device time it got here
        if self.offset is None or back or abs(delay - self.offset) > RESYNC_NS:
            if self.offset is not None:
                note(f"{self.label}: re-anchored, delay changed {(delay - self.offset) / 1e9:+.3f}s")
            self.offset = delay                     # first frame, a step back or a big jump, start over
            self.win_min, self.win_end = delay, now + WINDOW_NS
        elif delay < self.offset:
            self.offset = delay                     # fastest so far, lower the anchor now
        self.win_min = min(self.win_min, delay)
        if now >= self.win_end:            # let the anchor creep up again (device clock slower)
            self.offset, self.win_min, self.win_end = self.win_min, delay, now + WINDOW_NS
        pts = max(t + self.offset, self.last_pts + 1)   # never equal to or before the previous one
        self.last_pts = pts
        return pts


def main(stream):
    ep = HcNetSdkLanEndpoint(serial=SERIAL, host=HOST)
    dmx = P.VideoDemux()
    vclk, aclk = ClockMap(90000, f"{stream} video"), ClockMap(16000, f"{stream} audio")
    au = bytearray()             # the picture being collected
    au_rtp = None                # its device timestamp
    au_now = 0                   # arrival of its last piece, the time it is stamped with
    out = bytearray()            # annex-b of the current frame, filled by dmx.process

    # log in and start live view
    with L.open_hcnetsdk_command_port_generated_multi_socket_stream(
            ep, P.build_plan(stream), password=load_code(), local_ip=LOCAL_IP) as st:
        st.start()
        for pkt in st.iter_packets():
            now = time.monotonic_ns()                  # arrival time of this packet
            for frame in L._iter_idmx_local_packet_frame(pkt.body):   # a packet can hold several frames
                hs = L._idmx_local_frame_header_size(frame)
                if hs is None:
                    continue                           # not an idmx frame
                f = L._idmx_local_frame_transport_fields(frame, hs)
                rtp = f.get("rtp_timestamp")
                if f.get("rtp_payload_type") == 104:   # rtp payload type 104 = audio (96 = video, see pull.py)
                    if WITH_AUDIO and rtp is not None:
                        # an aac frame is 1024 samples, so frame i starts 1024*i ticks after the packet's timestamp
                        for i, adts in enumerate(P.audio_aus(frame, hs)):
                            emit(b"A", aclk.pts((rtp + 1024 * i) & 0xFFFFFFFF, now), adts)
                    continue
                del out[:]
                if not dmx.process(frame, hs, out) or rtp is None:
                    continue                           # not video, or no timestamp
                # a picture is complete when a frame with a new timestamp arrives, so it is sent then
                # this costs one frame of delay, and the last picture before the stream ends is never sent
                if au_rtp is not None and rtp != au_rtp and au:
                    emit(b"V", vclk.pts(au_rtp, au_now), bytes(au))
                    del au[:]
                au_rtp = rtp
                au += out
                au_now = now


if __name__ == "__main__":
    try:
        main(sys.argv[1] if len(sys.argv) > 1 else "main")
    except (BrokenPipeError, KeyboardInterrupt):
        pass                                           # bridge.py closed the pipe, or ctrl-c, exit quietly
