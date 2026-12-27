#!/usr/bin/env python3
"""Two-way RTSP/ONVIF server for the doorbell, so go2rtc / Frigate can watch it and talk back through it.
LAN only.

It makes the doorbell look like an ordinary IP camera:

- RTSP: the standard protocol cameras stream with. A client asks for a mount (a path like
  rtsp://host:8554/doorbell) and gets its video and audio as RTP packets.
- mounts: one per device stream, by default doorbell = main (4K) and doorbell_sub = sub (720p).
- ONVIF backchannel: an RTSP extension (the client sends "Require: www.onvif.org/ver20/backchannel")
  that adds a third track going the other way, client to camera, for talk-back. GStreamer's
  gst-rtsp-server implements it (RTSPOnvifServer), that's why this is built on GStreamer.

forward, doorbell to client:
  pull_es.py records (H.264 pictures and AAC frames, already timestamped) go to one Feeder per mount,
  which hands each record to every client's pipeline through an appsrc (GStreamer's "push data in
  from python" element). h264parse ! rtph264pay and aacparse ! rtpmp4gpay turn them into RTP.
  A new client first gets the pictures since the last keyframe (a full picture, the others only
  carry changes) replayed, so it shows video at once instead of waiting up to 4 s for the next one.

backchannel, client to doorbell speaker:
  RTP PCMU (G.711, 8 kHz phone audio) is decoded and resampled to 16 kHz, then fed to talk_sink.py,
  which plays it through the doorbell. The doorbell talk session is opened on the first audio and
  closed when no talk-back audio arrives for TALK_IDLE_S, on TEARDOWN or on disconnect, so an idle
  viewer (or Frigate's always-on recording) never holds the doorbell's audio channel. A client that
  keeps sending, even silence, keeps the speaker. One talker at a time.

pull_es.py and talk_sink.py are started on demand as child processes. They inherit this environment
and read the device code themselves.

env:
  DOORBELL_HOST, DOORBELL_SERIAL, LOCAL_IP      passed to pull_es.py / talk_sink.py (see ezcommon.py)
  DOORBELL_PASS                                 the device's 6-char code, or:
  DOORBELL_PASS_FILE                            get-code's JSON file {serial: code}, default /data/device_auth_codes.json
  RTSP_PORT=8554  MOUNTS="doorbell=main,doorbell_sub=sub"
  BACKCHANNEL_CODEC=PCMU|PCMA   TALK_IDLE_S=1.5   FEED_LINGER_S=10
  NO_AUDIO=1 (drop the forward audio track)     LOG_LEVEL=INFO
"""
import logging
import os
import queue
import signal
import subprocess
import sys
import threading
import time

import gi

from ezcommon import REC, load_code

gi.require_version("Gst", "1.0")
gi.require_version("GstRtsp", "1.0")
gi.require_version("GstRtspServer", "1.0")
from gi.repository import GLib, Gst, GstRtsp, GstRtspServer  # noqa: E402

Gst.init(None)

log = logging.getLogger("bridge")
HERE = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable or "python3"

RTSP_PORT = os.environ.get("RTSP_PORT", "8554")
MOUNTS = os.environ.get("MOUNTS", "doorbell=main,doorbell_sub=sub")
BC_CODEC = os.environ.get("BACKCHANNEL_CODEC", "PCMU").upper()
TALK_IDLE_S = float(os.environ.get("TALK_IDLE_S", "1.5"))
TALK_RETRY_S = 2.0          # don't respawn a failed talk_sink.py (device unreachable) sooner than this
FEED_LINGER_S = float(os.environ.get("FEED_LINGER_S", "10"))
FEED_STALL_S = 20.0         # a running pull_es.py with no picture for this long is restarted
NO_AUDIO = bool(os.environ.get("NO_AUDIO"))
BACKCHANNEL_REQ = "www.onvif.org/ver20/backchannel"


def kill_group(p, timeout=5):
    """Stop a pull_es.py: SIGTERM its process group (it runs in its own session), SIGKILL if it doesn't respond."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(p.pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        try:
            p.wait(timeout)
            return
        except subprocess.TimeoutExpired:
            pass


# --------------------------------------------------------------------------- forward feeder
MS = 1_000_000                              # one millisecond in ns, gstreamer times are ns
DRIFT_NS = 1_000_000_000                    # audio and video further apart than this are logged


def is_keyframe(au):
    """True if the Annex-B access unit holds an h264 IDR (nal type 5), a keyframe a decoder can start from."""
    # walk the 00 00 01 start codes, the byte after each is the nal header, its low 5 bits the type
    # https://datatracker.ietf.org/doc/html/rfc6184#section-1.3
    i = au.find(b"\x00\x00\x01")
    while 0 <= i < len(au) - 3:
        if au[i + 3] & 0x1F == 5:
            return True
        i = au.find(b"\x00\x00\x01", i + 3)
    return False


class Client:
    """One RTSP client's pipeline: its two appsrcs, and turning record timestamps into its own times."""

    def __init__(self, name, vsrc, asrc):
        self.name = name                    # the mount, for the log
        self.vsrc, self.asrc = vsrc, asrc   # video and audio appsrc, asrc is None with NO_AUDIO
        self.ref = vsrc          # state + base_time are distributed to every element by the pipeline
        self.last = {b"V": -1, b"A": -1}    # last pts pushed per track
        self.held = {b"V": False, b"A": False}   # timestamps currently held back, logged once
        self.primed = False                 # got its keyframe replay yet

    def running_time(self, abs_ns):
        # a pipeline times buffers from when it started playing (base_time), on gstreamer's clock
        # that clock is CLOCK_MONOTONIC like pull_es.py's timestamps, so one subtraction converts them
        # https://gstreamer.freedesktop.org/documentation/additional/design/synchronisation.html
        _, cur, _ = self.ref.get_state(0)
        if cur != Gst.State.PLAYING:
            return None
        return abs_ns - self.ref.get_base_time()

    def push(self, kind, rt, data, duration=None):
        # hand one picture or aac frame to this client's pipeline, stamped with its running time
        src = self.vsrc if kind == b"V" else self.asrc
        if src is None:
            return
        back = self.last[kind] + MS - rt
        if back > DRIFT_NS and not self.held[kind]:
            log.warning("[%s] client %s timestamps went back %.3fs, holding them", self.name, kind.decode(), back / 1e9)
            self.held[kind] = True
        elif back <= 0 and self.held[kind]:
            log.info("[%s] client %s timestamps caught up", self.name, kind.decode())
            self.held[kind] = False
        rt = max(rt, self.last[kind] + MS, 0)        # strictly increasing per stream
        self.last[kind] = rt
        buf = Gst.Buffer.new_wrapped(data)
        buf.pts = rt
        if duration:
            buf.duration = duration
        src.emit("push-buffer", buf)

    def eos(self):
        # end of stream, the client sees the stream end and reconnects
        for src in (self.vsrc, self.asrc):
            if src is not None:
                src.emit("end-of-stream")


class Feeder:
    """One pull_es.py per stream; its timestamped access units are fanned out to every active
    client pipeline's appsrcs. A new client is fast-started from the cached current GOP.

    Started on the first client, stopped FEED_LINGER_S after the last one leaves, restarted with
    backoff if pull_es.py dies or sends no picture for FEED_STALL_S while clients are attached."""

    def __init__(self, name, stream):
        self.name, self.stream = name, stream
        self.lock = threading.Lock()
        self.clients = set()
        self.proc = None
        self.gop = []                       # [(abs_pts, au)] since the last keyframe, for fast start
        self.last = {b"V": None, b"A": None}   # last pts from pull_es.py per track, to spot drift
        self.drifting = False
        self.idle_since = time.monotonic()
        self.last_video = time.monotonic()  # when pull_es.py last sent a picture, to spot a stuck feed
        self.started = time.monotonic()     # when the current pull_es.py was started
        self.audio_warned = False           # "video but no audio" logged for this run
        self.backoff = 2.0                  # wait before the next restart, doubles per failure
        self.retry_at = 0.0                 # no restart before this, after a failure
        self.generation = 0                 # bumped per pull_es.py run, records of an old run are ignored
        threading.Thread(target=self._supervise, daemon=True, name=f"sup-{name}").start()

    # -- client registration
    def add(self, client):
        with self.lock:
            self.clients.add(client)
            self._ensure_running()
            n = len(self.clients)
        log.info("[%s] client attached (%d active)", self.name, n)

    def remove(self, client):
        with self.lock:
            self.clients.discard(client)
            if not self.clients:
                self.idle_since = time.monotonic()
            n = len(self.clients)
        log.info("[%s] client detached (%d active)", self.name, n)

    # -- process management
    def _ensure_running(self):
        if self.proc is not None and self.proc.poll() is None:
            return
        if time.monotonic() < self.retry_at:
            return                              # restart pending, the supervisor starts it on time
        self.generation += 1
        self.idle_since = time.monotonic()      # grace period before the first client attaches
        self.last_video = time.monotonic()      # login and first keyframe count against FEED_STALL_S
        self.started = time.monotonic()
        self.audio_warned = False
        self.gop = []
        self.last = {b"V": None, b"A": None}
        self.drifting = False
        cmd = [PY, os.path.join(HERE, "pull_es.py"), self.stream]
        log.info("[%s] starting pull_es.py %s", self.name, self.stream)
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stdin=subprocess.DEVNULL,
                                     start_new_session=True)
        threading.Thread(target=self._read, args=(self.proc, self.generation), daemon=True,
                         name=f"read-{self.name}").start()

    def stop(self):
        with self.lock:
            p, self.proc = self.proc, None
        if p is not None and p.poll() is None:
            kill_group(p)

    def _retry_later(self, why):
        # called with the lock held: no restart for self.backoff, then wait twice as long next time
        log.warning("[%s] %s, next start in %.0fs", self.name, why, self.backoff)
        self.retry_at = time.monotonic() + self.backoff
        self.backoff = min(self.backoff * 2, 30.0)

    def _supervise(self):
        while True:
            time.sleep(1.0)
            with self.lock:
                alive = self.proc is not None and self.proc.poll() is None
                if not self.clients:
                    if alive and time.monotonic() - self.idle_since > FEED_LINGER_S:
                        log.info("[%s] no clients for %.0fs, stopping feed", self.name, FEED_LINGER_S)
                        p, self.proc = self.proc, None
                        threading.Thread(target=kill_group, args=(p,), daemon=True).start()
                    continue
                # a pull_es.py can keep running with no pictures, then new clients wait forever
                if alive and time.monotonic() - self.last_video > FEED_STALL_S:
                    p, self.proc = self.proc, None
                    threading.Thread(target=kill_group, args=(p,), daemon=True).start()
                    self._retry_later(f"no video for {FEED_STALL_S:.0f}s")
                elif alive:
                    if self.gop and time.monotonic() - self.started > FEED_STALL_S:
                        self.backoff = 2.0      # pictures for a while, the doorbell works again
                elif time.monotonic() >= self.retry_at:
                    self._ensure_running()

    def _read(self, proc, gen):
        # read pull_es.py's records (13-byte REC header + payload, see ezcommon.py) until it exits
        f = proc.stdout
        nbytes = 0
        try:
            while True:
                hdr = f.read(REC.size)
                if len(hdr) < REC.size:
                    break
                kind, pts, n = REC.unpack(hdr)
                data = f.read(n)
                if len(data) < n:
                    break
                nbytes += n
                if gen != self.generation:      # superseded feed: drain, don't feed the new session
                    continue
                self._dispatch(kind, pts, data)
        except Exception:
            log.exception("[%s] feed reader failed", self.name)
            kill_group(proc)                # nobody reads its pipe anymore, it would block forever
        rc = proc.wait()
        log.info("[%s] pull_es.py ended rc=%s after %.1f MB", self.name, rc, nbytes / 1e6)
        with self.lock:
            if gen == self.generation:
                # the stream stalls until pull_es.py is restarted: end current pipelines so
                # clients reconnect cleanly (go2rtc / Frigate do this automatically)
                for c in list(self.clients):
                    c.eos()
                if self.proc is proc:
                    self._retry_later(f"pull_es.py ended rc={rc}")   # ended by itself, not stopped by us

    def _dispatch(self, kind, pts, data):
        # log when audio and video from pull_es.py move apart (e.g. audio stopped), and when they are back
        self.last[kind] = pts
        v, a = self.last[b"V"], self.last[b"A"]
        if v is not None and a is not None:
            gap = a - v
            if abs(gap) > DRIFT_NS and not self.drifting:
                log.warning("[%s] audio is %+.3fs from video", self.name, gap / 1e9)
                self.drifting = True
            elif abs(gap) <= DRIFT_NS and self.drifting:
                log.info("[%s] audio back in step with video (%+.3fs)", self.name, gap / 1e9)
                self.drifting = False
        # remember the pictures since the last keyframe, then send this record to every client
        if kind == b"V":
            self.last_video = time.monotonic()
            # gstreamer answers a new client only once every track has data, so no audio = no new clients
            if (not NO_AUDIO and self.last[b"A"] is None and not self.audio_warned
                    and self.last_video - self.started > FEED_STALL_S):
                log.warning("[%s] video but no audio for %.0fs, new clients can't connect until audio "
                            "arrives, set NO_AUDIO=1 if the doorbell sends none", self.name, FEED_STALL_S)
                self.audio_warned = True
            if is_keyframe(data):
                self.gop = [(pts, data)]
            elif self.gop:
                self.gop.append((pts, data))
                if len(self.gop) > 600:         # sanity bound (~40 s @15fps)
                    self.gop = []               # restart at the next keyframe
        with self.lock:
            clients = list(self.clients)
        for c in clients:
            rt = c.running_time(pts)
            if rt is None:
                continue                    # not playing yet
            if kind == b"V":
                if not c.primed:
                    c.primed = True
                    # fast start: replay the current GOP (keyframe first), compressed into the
                    # last few ms, so the client does not wait for the next IDR (GOP = 4 s)
                    backlog = self.gop[:-1] if self.gop and self.gop[-1][1] is data else []
                    for i, (_, au) in enumerate(backlog):
                        c.push(b"V", rt - (len(backlog) - i) * MS, au)
                c.push(b"V", rt, data)
            else:
                c.push(b"A", rt, data, 64 * MS)   # an aac frame is 1024 samples, 64 ms at 16 khz


# --------------------------------------------------------------------------- talk path
class Talk:
    """The doorbell speaker, shared by all clients. Feeds backchannel audio (raw 16-bit 16 kHz mono)
    to talk_sink.py, which opens the doorbell talk session on the first audio. One speaker: the
    first client to send audio owns it until idle. The blocking pipe write happens in a
    per-session writer thread, outside self.lock."""

    def __init__(self):
        self.lock = threading.Lock()
        self.proc = None         # the running talk_sink.py, None when nobody talks
        self.q = None            # audio chunks waiting for the writer thread
        self.owner = None        # the client that owns the speaker
        self.last = 0.0          # when its last audio arrived, for the idle watchdog
        self.bytes = 0           # audio sent this session, 32000 bytes = 1 s
        self.retry_at = 0.0      # no new talk_sink.py before this, after a failure
        threading.Thread(target=self._watchdog, daemon=True, name="talk-watchdog").start()

    def feed(self, owner, pcm):
        # one chunk of backchannel audio from a client, starts the talk session if needed
        with self.lock:
            now = time.monotonic()
            if self.proc is not None and self.proc.poll() is not None:
                self._close("talk_sink exited", failed=True)
            if self.proc is None:
                if now < self.retry_at:
                    return                  # cooling down after a failed talk_sink
                log.info("backchannel audio started -> opening talk session")
                self.proc = subprocess.Popen([PY, os.path.join(HERE, "talk_sink.py")], stdin=subprocess.PIPE)
                self.q, self.owner, self.bytes = queue.Queue(), owner, 0
                threading.Thread(target=self._writer, args=(self.proc, self.q), daemon=True).start()
            if owner is not self.owner:
                return                      # someone else is talking
            self.last = now
            if self.q.qsize() < 100:        # ~2 s backlog; beyond that talk_sink is stalled: drop
                self.q.put(pcm)
                self.bytes += len(pcm)

    def _writer(self, proc, q):
        try:
            for pcm in iter(q.get, None):   # None = end of session -> EOF to talk_sink
                proc.stdin.write(pcm)
                proc.stdin.flush()
        except (BrokenPipeError, OSError):
            with self.lock:
                if self.proc is proc:
                    self._close("talk_sink pipe closed", failed=True)
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass

    def release(self, owner, why):
        with self.lock:
            if self.proc is not None and owner is self.owner:
                self._close(why)

    def _close(self, why, failed=False):
        p, self.proc, self.owner = self.proc, None, None
        if failed:
            self.retry_at = time.monotonic() + TALK_RETRY_S
            why += f"; not reopening for {TALK_RETRY_S:.0f}s"
        log.info("closing talk session (%s), %.1fs of audio sent", why, self.bytes / 32000)
        self.q.put(None)

        def reap():
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                p.terminate()               # also unblocks a writer stuck on a full pipe
                try:
                    p.wait(5)
                except subprocess.TimeoutExpired:
                    p.kill()
        threading.Thread(target=reap, daemon=True).start()

    def _watchdog(self):
        while True:
            time.sleep(0.25)
            with self.lock:
                if self.proc is not None and time.monotonic() - self.last > TALK_IDLE_S:
                    self._close(f"no backchannel audio for {TALK_IDLE_S}s")


TALK = Talk()


# --------------------------------------------------------------------------- pipelines
def forward_launch():
    # the per-client forward pipeline in gst-launch syntax, pay0 and pay1 become the rtsp tracks
    # appsrc = we push the data in, is-live + format=time = a live source timed by our pts,
    # leaky-type=downstream = if a client falls behind, drop its oldest data instead of blocking
    # h264parse config-interval=-1 = repeat sps/pps (the decoder setup) before every keyframe
    # rtph264pay / rtpmp4gpay = cut into rtp packets, rfc 6184 for h264, rfc 3640 for aac
    # https://gstreamer.freedesktop.org/documentation/app/appsrc.html
    s = ("( appsrc name=vsrc is-live=true format=time do-timestamp=false min-latency=0 "
         "caps=\"video/x-h264,stream-format=(string)byte-stream,alignment=(string)au\" "
         "max-bytes=30000000 leaky-type=downstream "
         "! h264parse config-interval=-1 ! rtph264pay pt=96 config-interval=-1 name=pay0 ")
    if not NO_AUDIO:
        s += ("appsrc name=asrc is-live=true format=time do-timestamp=false min-latency=0 "
              "caps=\"audio/mpeg,mpegversion=(int)4,stream-format=(string)adts,rate=(int)16000,channels=(int)1\" "
              "max-bytes=2000000 leaky-type=downstream "
              "! aacparse ! rtpmp4gpay pt=97 name=pay1 ")
    return s + ")"


def backchannel_launch():
    # the per-client talk-back pipeline, from the client's rtp to raw 16 khz audio for talk_sink.py
    # gst-rtsp-server feeds the incoming rtp into the element named depay_backchannel
    # pcmu / pcma = g.711 mu-law / a-law, 8 khz phone audio, both rtp payload types are fixed (0 / 8)
    # appsink sync=false = hand audio over as soon as it arrives, drop=true = drop rather than pile up
    if BC_CODEC == "PCMA":
        rtp, dec = "payload=8,clock-rate=8000,encoding-name=PCMA", "rtppcmadepay ! alawdec"
    else:
        rtp, dec = "payload=0,clock-rate=8000,encoding-name=PCMU", "rtppcmudepay ! mulawdec"
    return (f"( capsfilter caps=\"application/x-rtp,media=audio,{rtp}\" name=depay_backchannel "
            f"! {dec} ! audioconvert ! audioresample "
            "! audio/x-raw,format=S16LE,channels=1,rate=16000,layout=interleaved "
            "! appsink name=talk_appsink emit-signals=true sync=false async=false max-buffers=50 drop=true )")


class DoorbellFactory(GstRtspServer.RTSPOnvifMediaFactory):
    """ONVIF factory: one pipeline per client, H.264 + AAC forward plus the backchannel."""

    def __init__(self, feeder):
        super().__init__()
        self.feeder = feeder
        self.set_media_gtype(GstRtspServer.RTSPOnvifMedia)
        self.set_shared(False)             # one pipeline per client (each may own a backchannel)
        self.set_latency(200)              # jitter buffer for the incoming backchannel rtp, ms
        self.set_launch(forward_launch())
        self.set_backchannel_launch(backchannel_launch())
        self.connect("media-configure", self._on_media_configure)

    def _on_media_configure(self, factory, media):
        # a client's pipeline was just built, hook its appsrcs to the feeder and its appsink to TALK
        el = media.get_element()
        client = Client(self.feeder.name, el.get_by_name("vsrc"), el.get_by_name("asrc"))
        sink = el.get_by_name("talk_appsink")
        talk = sink is not None
        log.info("[%s] media configured (backchannel: %s)", self.feeder.name, talk)
        # rtp timestamps start random per track and client, go2rtc keeps them across reconnects: share one clock
        now = time.monotonic_ns()
        for name, rate in (("pay0", 90000), ("pay1", 16000)):
            pay = el.get_by_name(name)
            if pay is not None:
                pay.set_property("timestamp-offset", (now * rate // 1_000_000_000) & 0xFFFFFFFF)
        if talk:
            # the handler gets the client, not media: media owns the sink, that would be a cycle never freed
            sink.connect("new-sample", self._on_talk_sample, client)
        self.feeder.add(client)

        def unprepared(m):
            self.feeder.remove(client)
            if talk:
                TALK.release(client, "backchannel closed")
        media.connect("unprepared", unprepared)

    @staticmethod
    def _on_talk_sample(sink, owner):
        # one chunk of decoded backchannel audio, copied out of gstreamer and passed to TALK
        sample = sink.emit("pull-sample")
        if sample is not None:
            buf = sample.get_buffer()
            ok, info = buf.map(Gst.MapFlags.READ)
            if ok:
                try:
                    TALK.feed(owner, bytes(info.data))
                finally:
                    buf.unmap(info)
        return Gst.FlowReturn.OK


# --------------------------------------------------------------------------- server
def on_client_connected(server, client):
    # logging only, who connected and whether they asked for the backchannel
    ip = client.get_connection().get_ip()
    log.info("RTSP client connected from %s", ip)

    def on_setup(c, ctx):
        res, val = ctx.request.get_header(GstRtsp.RTSPHeaderField.REQUIRE, 0)
        if res == GstRtsp.RTSPResult.OK and BACKCHANNEL_REQ in (val or ""):
            caps = ctx.stream.get_caps() if ctx.stream else None
            log.info("%s SETUP backchannel %s", ip, caps.to_string() if caps else "")

    client.connect("setup-request", on_setup)
    client.connect("closed", lambda c: log.info("RTSP client %s closed", ip))


def main():
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    load_code()  # fail fast if the code is missing
    if BC_CODEC not in ("PCMU", "PCMA"):
        raise SystemExit(f"ERR: BACKCHANNEL_CODEC must be PCMU or PCMA, got {BC_CODEC!r}. Check README.md for more info.")
    server = GstRtspServer.RTSPOnvifServer.new()
    server.set_service(RTSP_PORT)
    server.get_thread_pool().set_max_threads(-1)
    mounts = server.get_mount_points()
    feeders = []
    for item in MOUNTS.split(","):
        name, _, stream = item.strip().partition("=")
        if not name:
            continue
        stream = stream or "main"
        if stream not in ("main", "sub"):
            raise SystemExit(f"ERR: MOUNTS entry {item.strip()!r}: stream must be main or sub. Check README.md for more info.")
        feeder = Feeder(name, stream)
        feeders.append(feeder)
        factory = DoorbellFactory(feeder)
        mounts.add_factory("/" + name, factory)
        log.info("mount rtsp://<host>:%s/%s  (stream %s, backchannel %s/8000)", RTSP_PORT, name,
                 stream, BC_CODEC)
    server.connect("client-connected", on_client_connected)
    # drop sessions whose client vanished without teardown (e.g. a udp viewer that went to sleep)
    GLib.timeout_add_seconds(10, lambda: server.get_session_pool().cleanup() >= 0)
    if server.attach(None) == 0:
        raise SystemExit(f"ERR: Cannot bind RTSP port {RTSP_PORT}, is something else on it? Check README.md for more info.")
    loop = GLib.MainLoop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, loop.quit)
    log.info("GStreamer %s, RTSP/ONVIF bridge listening on :%s", Gst.version_string(), RTSP_PORT)
    loop.run()
    log.info("shutting down")
    TALK.release(TALK.owner, "shutdown")
    for f in feeders:
        f.stop()


if __name__ == "__main__":
    main()
