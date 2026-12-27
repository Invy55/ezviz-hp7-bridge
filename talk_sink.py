#!/usr/bin/env python3
"""Viewer's voice out of the doorbell speaker, for bridge.py. LAN only.

bridge.py starts one of these when a viewer starts talking (the ONVIF backchannel, the RTSP
stream that goes from the viewer to the camera) and closes its stdin when they stop.

- input: raw PCM on stdin, 16-bit 16 kHz mono (s16le), the plain sample values with no header.
- encoding: ffmpeg turns it into AAC-LC 16 kHz mono with ADTS headers, the only audio format the
  doorbell's talk channel accepts.
- talk session: the doorbell's speaker channel, one user at a time. It is only opened on the first
  real audio, so a viewer who never speaks doesn't hold it, and closed when stdin ends.

On exit (stdin closed, error, or SIGTERM from bridge.py) ffmpeg is killed too, so it never outlives us.

env: DOORBELL_HOST, DOORBELL_SERIAL, DOORBELL_PASS or DOORBELL_PASS_FILE, LOCAL_IP, FFMPEG(=ffmpeg)
"""
import contextlib
import os
import signal
import subprocess
import sys
import threading
from pyezvizapi.streaming.local.hcnetsdk.talk import iter_hcnetsdk_talk_aac_frames

from ezcommon import client

FFMPEG = os.environ.get("FFMPEG", "ffmpeg")

# sigterm normally kills without cleanup, turn it into an exit so the finally below runs
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

# ffmpeg: raw s16le 16k mono PCM (stdin) -> AAC-LC 16k mono ADTS (stdout), 32 kbit/s is plenty for voice
enc = subprocess.Popen(
    [FFMPEG, "-hide_banner", "-loglevel", "error", "-f", "s16le", "-ar", "16000", "-ac", "1",
     "-i", "pipe:0", "-c:a", "aac", "-b:a", "32k", "-f", "adts", "pipe:1"],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE)

# copy the viewer's mic PCM from bridge.py (our stdin) -> ffmpeg stdin
def feed():
    try:
        while True:
            b = os.read(0, 3200)              # up to 100 ms of s16le/16000, raw fd so exit never waits on it
            if not b:
                break
            enc.stdin.write(b)
            enc.stdin.flush()
    except (BrokenPipeError, OSError):
        pass
    finally:
        try:
            enc.stdin.close()                 # ffmpeg sees eof, flushes and exits
        except OSError:
            pass
threading.Thread(target=feed, daemon=True).start()

cli = client()
sent = 0                                      # frames sent, only for the log line at the end
try:
    with contextlib.ExitStack() as stack:     # closes the talk session if it was opened
        talk = None
        # splits ffmpeg's output into whole AAC frames, using the length in each ADTS header
        for frame in iter_hcnetsdk_talk_aac_frames(enc.stdout):
            if talk is None:                  # lazy open on first real audio
                # channel 1 = the doorbell speaker, 5 s limit per network step, 1 h hard cap per session
                talk = stack.enter_context(cli.open_talk(voice_channel=1, timeout=5.0, duration_seconds=3600))
                print("talk session opened (mic active)", file=sys.stderr)
            talk.send_audio(frame)            # not paced, frames go out as fast as the client's audio arrives
            sent += 1
finally:
    enc.kill()                                # no-op if ffmpeg already exited
    enc.wait()
    print(f"talk_sink done, sent {sent} frames", file=sys.stderr)
