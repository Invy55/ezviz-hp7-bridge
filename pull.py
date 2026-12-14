"""Doorbell live view and demux, imported by pull_es.py. LAN only.

Opens the doorbell's live view on its local port 8000 (the same protocol the iVMS app uses
on the LAN) and turns what the device sends into standard audio and video:

- IDMX: the device's own packet wrapper. Each frame carries one piece of video or audio plus an
  RTP-like header (sequence number, timestamp, payload type).
- video: H.264 only, the device is kept on it. Packets split across several frames (FU-A fragments)
  are glued back together, and the output is Annex-B: plain NAL units (the codec's basic blocks)
  each prefixed by a 00 00 00 01 start code, the layout every parser expects.
- audio: AAC-LC 16 kHz mono. Each device frame holds several AAC frames; they are split apart and
  each gets an ADTS header, a 7-byte prefix that makes a frame self-describing (rate, channels, size).

On import it checks that the private pylocalapi functions the demux relies on still exist, and
stops with a clear error if an upstream update renamed or removed them. Should never happen, since we
pin to a specific commit of pylocalapi, but better safe than having to deal with that later.
"""
import dataclasses
import sys
# pylocalapi is found via PYTHONPATH, the pinned copy in the image, set by the Dockerfile at build time
from pylocalapi import local_stream as L

# fail loudly if an upstream bump renamed/removed the reverse-engineered demux internals we rely on
# they are private (leading _) helpers, so upstream can change them without notice
_NEED = ("_append_h264_nal", "_append_idmx_h264_fu_a_payload",
         "_idmx_local_frame_header_size", "_idmx_local_frame_is_h264_transport",
         "_idmx_local_frame_rtp_timestamp",
         "_idmx_local_frame_sequence_number", "_idmx_local_frame_transport_fields",
         "_iter_idmx_local_packet_frame", "_looks_like_idmx_h264_clear_nal",
         "_looks_like_idmx_h264_fu_a_frame",
         "_strip_idmx_command_h264_record_trailer",
         "hcnetsdk_command_port_native_lan_live_view_plan",
         "open_hcnetsdk_command_port_generated_multi_socket_stream")
_missing = [n for n in _NEED if not hasattr(L, n)]
if _missing:
    raise SystemExit(f"ERR: pylocalapi.local_stream lacks expected symbols {_missing} - "
                     "the upstream lib changed; the demux needs re-checking against it. Check README.md for more info.")

TRAILER_PROBE = 20   # video frames looked at before deciding whether this session has trailers

# what the doorbell sends, aac-lc 16 khz mono - sample-rate index 8 = 16000 hz, channel config 1 = mono
# https://github.com/FFmpeg/FFmpeg/blob/master/libavcodec/mpeg4audio_sample_rates.h
AAC_SR_IDX, AAC_CH = 8, 1


def adts(n, sr_idx=AAC_SR_IDX, ch=AAC_CH):
    # why - the device sends bare aac frames with no rate or size, so aacparse in bridge.py can't read them
    # this 7-byte adts header in front of each n-byte frame tells it profile, rate, channels and length
    # field layout as ffmpeg reads it - https://github.com/FFmpeg/FFmpeg/blob/master/libavcodec/adts_header.c
    l = n + 7                                                    # the length field counts the header too
    return bytes([0xFF, 0xF1,                                    # sync word, mpeg-4, no crc
                  (1 << 6) | (sr_idx << 2) | (ch >> 2),          # profile aac-lc, rate index, channels high bit
                  ((ch & 3) << 6) | (l >> 11), (l >> 3) & 0xFF,  # channels low bits, length high bits
                  ((l & 7) << 5) | 0x1F, 0xFC])                  # length low bits, buffer fullness = vbr, 1 frame


def audio_aus(frame, hs):
    # why - one device audio frame packs several aac frames, bridge.py wants them one by one, each adts-wrapped
    # layout = au-headers length in bits (16) | one au-header per frame (13-bit size, 3-bit index) | the frames
    # https://datatracker.ietf.org/doc/html/rfc3640#section-3.2.1
    b = frame[hs:]                                               # skip the idmx frame header
    if len(b) < 2:
        return
    hl = int.from_bytes(b[:2], "big") // 8                       # header list length, bits to bytes
    off = 2 + hl                                                 # first aac frame starts after the header list
    for i in range(hl // 2):                                     # 2 bytes per au-header
        sz = int.from_bytes(b[2 + 2 * i:4 + 2 * i], "big") >> 3  # top 13 bits = frame size, drop the index
        if not 0 < sz <= len(b) - off:                           # a bad size, the rest can't be found anymore
            break
        yield adts(sz) + b[off:off + sz]
        off += sz


class VideoDemux:
    """Turns the device's H.264 video frames into Annex-B for h264parse in bridge.py, one frame at a time.
    The device is kept on H.264 (helper quality), so there is no codec detection."""

    def __init__(self):
        self.active_fu = None    # the nal being glued back from fragments, none between nals
        self.seen = 0            # video frames so far
        self.trailers = 0        # how many of them ended like a trailer

    def process(self, frame, hs, out):
        """Append this frame's Annex-B to `out` (cleared by caller). Returns False if it isn't video."""
        # rtp payload type 96 = video - skip anything else
        if not L._idmx_local_frame_is_h264_transport(frame, hs):
            return False
        # payload after the idmx header, minus the 3-4 byte trailer some sessions append
        # the lib spots it by content alone, so on a session without trailers it cuts real picture
        # bytes whenever they happen to look like one: trust it only if most frames really end that way
        raw = frame[hs:]
        cut = L._strip_idmx_command_h264_record_trailer(raw)
        self.seen += 1
        self.trailers += len(cut) != len(raw)
        if self.seen == TRAILER_PROBE:
            print(f"pull: video trailers {'on' if self.trailers * 2 > self.seen else 'off'} "
                  f"({self.trailers} of {self.seen} frames)", file=sys.stderr, flush=True)
        body = cut if self.seen <= TRAILER_PROBE or self.trailers * 2 > self.seen else raw
        seq = L._idmx_local_frame_sequence_number(frame, hs)   # seq + timestamp let the helper check
        ts = L._idmx_local_frame_rtp_timestamp(frame, hs)      # that fragments of one nal are consecutive
        # a fragment of one big nal, glued into active_fu and written out on the last piece
        # https://datatracker.ietf.org/doc/html/rfc6184#section-5.8
        if L._looks_like_idmx_h264_fu_a_frame(body):
            self.active_fu = L._append_idmx_h264_fu_a_payload(out, body, active_fu=self.active_fu,
                                                              sequence_number=seq, rtp_timestamp=ts)
        elif L._looks_like_idmx_h264_clear_nal(body):   # a whole nal, written straight out
            self.active_fu = None                        # drops any unfinished fragment
            L._append_h264_nal(out, body)
        return True


# live-view media request body; the middle word selects the stream: 0 = main (4K), 1 = sub (720p)
MEDIA_BODY = {"main": "000000010000000000000401", "sub": "000000010000000100000401"}


def build_plan(stream):
    # the request sequence pylocalapi replays to open live view, as recorded from iVMS
    # it asks for main, so for sub only the body of its "media" step is swapped
    stream = stream.lower()
    plan = L.hcnetsdk_command_port_native_lan_live_view_plan()
    body = MEDIA_BODY.get(stream)
    if body is None:
        raise SystemExit(f"ERR: Stream must be main or sub, got {stream!r}. Check README.md for more info.")
    if stream == "main":
        return plan
    if not any(getattr(st, "name", "") == "media" for st in plan.steps):   # else sub would silently get main
        raise SystemExit("ERR: pylocalapi's live view plan has no media step, can't select sub. Check README.md for more info.")
    steps = []
    for st in plan.steps:
        if getattr(st, "name", "") == "media":
            t = st.control_templates[0]
            st = dataclasses.replace(st, control_templates=(
                dataclasses.replace(t, body_tail=bytes.fromhex(body)),))
        steps.append(st)
    return dataclasses.replace(plan, steps=tuple(steps))
