"""TrackBin: one subscription's private scale/rate/encode/payload chain (stream doc §4.2, ADR-04).

queue(leaky) -> videorate -> videoconvertscale -> capsfilter[raw] -> encoder -> capsfilter[h264]
-> h264parse -> capsfilter[au] -> rtph264pay -> capsfilter[rtp]

The raw capsfilter is the track's control point: FPS/resolution changes only rewrite its caps
(ADR-05, validated in spikes T0.2/T0.5). The payloader and RTP caps never change, so SSRC, sequence
numbers and the SDP stay valid across reconfiguration.

Probes run on streaming threads and only touch counters/timestamps (threading doc rule 4). The one
exception that needs the GLib thread, a caps change seen at the encoder output, is posted.
"""

import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

import gi

gi.require_version("GstVideo", "1.0")
from gi.repository import Gst, GstVideo  # noqa: E402

from app.media.config import MediaSettings  # noqa: E402
from app.media.events import TrackConfig  # noqa: E402
from app.media.gst.encoders import Encoder  # noqa: E402
from app.media.policy import SourceInfo, framerate_fraction  # noqa: E402

PostToGlib = Callable[..., None]
# (subscription_id, width, height, fps_num, fps_den), called on the GLib thread
OnOutputCaps = Callable[[str, int, int, int, int], None]

_LATENCY_SAMPLES = 512
_RATE_MAX_DUPLICATION_NS = 1_000_000_000
_MAX_IN_FLIGHT = 8


@dataclass(slots=True)
class TrackCounters:
    frames: int = 0
    bytes: int = 0
    keyframes: int = 0
    last_out: float = 0.0  # time.monotonic() of the last encoded buffer, 0 before the first


class TrackBin:
    def __init__(
        self,
        subscription_id: str,
        config: TrackConfig,
        source: SourceInfo | None,
        *,
        settings: MediaSettings,
        encoder: Encoder,
        profile_level_id: str,
        post_to_glib: PostToGlib,
        on_output_caps: OnOutputCaps,
        ssrc: int | None = None,
        timestamp_offset: int | None = None,
        seqnum_offset: int | None = None,
    ) -> None:
        self.subscription_id = subscription_id
        self.config = config
        self.encoder = encoder
        self.counters = TrackCounters()
        self.latencies_ms: deque[float] = deque(maxlen=_LATENCY_SAMPLES)
        self._settings = settings
        self._post = post_to_glib
        self._on_output_caps = on_output_caps
        # Encode latency pairs frames by arrival order, not PTS: x264enc rewrites timestamps (it adds a
        # 1000 h offset and re-bases them), so a PTS lookup never matches. Order is safe to rely on because
        # the encoder runs with bframes=0 + zero-latency and nothing between the probes drops frames.
        self._in_flight: deque[float] = deque()

        self.bin = Gst.Bin.new(f"track-{subscription_id}")
        queue = _make("queue")
        # Own streaming thread per track so a slow encoder never stalls the Raw Tee or sibling tracks;
        # 2 buffers + leaky downstream drops stale frames instead of building delay (ADR-09).
        queue.set_property("max-size-buffers", 2)
        queue.set_property("max-size-bytes", 0)
        queue.set_property("max-size-time", 0)
        Gst.util_set_object_arg(queue, "leaky", "downstream")
        rate = _make("videorate")
        _configure_rate(rate)
        scale = _make("videoconvertscale")
        # QoS off: GstVideoFilter enables it by default, and lateness reported by webrtcbin's sink with a
        # 200 ms RTSP jitterbuffer upstream makes the converter drop frames on its own (measured: 30 and
        # 15 fps tracks pinned at 7.5 fps on MediaMTX streams). Frame pacing belongs to videorate and the
        # leaky queue alone.
        scale.set_property("qos", False)
        self.raw_caps = _make("capsfilter", "raw_caps")
        # delayed: buffers already in flight with the old caps are still accepted during a change
        # (both modes passed spike T0.2; delayed is the more tolerant one).
        Gst.util_set_object_arg(self.raw_caps, "caps-change-mode", "delayed")
        self.raw_caps.set_property("caps", raw_caps_for(config, source, encoder.raw_format))
        self.encoder_elements = encoder.build(config)
        h264_caps = _make("capsfilter")
        h264_caps.set_property("caps", Gst.Caps.from_string("video/x-h264,profile=constrained-baseline"))
        parse = _make("h264parse")
        au_caps = _make("capsfilter")
        au_caps.set_property(
            "caps", Gst.Caps.from_string("video/x-h264,alignment=au,stream-format=byte-stream")
        )
        pay = _make("rtph264pay")
        # SPS/PPS with every IDR so a decoder can start at any keyframe (stream doc §4.2 notes).
        pay.set_property("config-interval", -1)
        Gst.util_set_object_arg(pay, "aggregate-mode", "zero-latency")
        pay.set_property("pt", settings.payload_type)
        # Stream identity is owned by the webrtcbin slot (see session.Slot), not by this short-lived bin.
        if ssrc is not None:
            pay.set_property("ssrc", ssrc)
        if timestamp_offset is not None:
            pay.set_property("timestamp-offset", timestamp_offset)
        if seqnum_offset is not None:
            pay.set_property("seqnum-offset", seqnum_offset)
        self._pay = pay
        rtp_caps = _make("capsfilter")
        # The output gate sits on whole H.264 access units, before the payloader: there a keyframe is
        # recognizable (no DELTA_UNIT flag), and nothing dropped ever consumes RTP sequence numbers.
        self._gate_pad = au_caps.get_static_pad("src")
        self._gate: _OutputGate | None = None
        self._gate_probe: int | None = None
        # profile-level-id is pinned here: rtph264pay alone advertises no level and per-resolution
        # sprop-parameter-sets; this field makes the offer carry exactly the negotiated ceiling (spike T0.5).
        # The SSRC is pinned too: an offer is created before the new branch has pushed caps, so webrtcbin
        # only sees these filter caps. Without ssrc the m-line has no a=ssrc, every bundled m-line shares
        # PT 96 and the receiver routes the new SSRC to the first m-line (measured: track 2 frames arrived
        # on video0).
        rtp_fields = (
            f"application/x-rtp,media=video,encoding-name=H264,payload={settings.payload_type},"
            f"clock-rate=90000,profile-level-id=(string){profile_level_id},packetization-mode=(string)1"
        )
        if ssrc is not None:
            rtp_fields += f",ssrc=(uint){ssrc}"
        rtp_caps.set_property("caps", Gst.Caps.from_string(rtp_fields))

        chain = [
            queue,
            rate,
            scale,
            self.raw_caps,
            *self.encoder_elements,
            h264_caps,
            parse,
            au_caps,
            pay,
            rtp_caps,
        ]
        for el in chain:
            self.bin.add(el)
        for upstream, downstream in zip(chain, chain[1:], strict=False):
            if not upstream.link(downstream):
                raise RuntimeError(f"failed to link {upstream.get_name()} -> {downstream.get_name()}")
        self.bin.add_pad(Gst.GhostPad.new("sink", queue.get_static_pad("sink")))
        self.bin.add_pad(Gst.GhostPad.new("src", rtp_caps.get_static_pad("src")))

        enc_src = self.encoder_elements[-1].get_static_pad("src")
        self._probes: list[tuple[Gst.Pad, int]] = [
            (enc_src, enc_src.add_probe(Gst.PadProbeType.BUFFER, self._on_encoded)),
            (enc_src, enc_src.add_probe(Gst.PadProbeType.EVENT_DOWNSTREAM, self._on_encoder_event)),
        ]
        # A track's renegotiation stops at its own queue: the converter adapts any source caps to the
        # track's caps, so the shared source never needs to renegotiate. Letting RECONFIGURE reach the
        # source makes its streaming thread re-run the allocation query through the tee, and that
        # serialized query waits on every sibling branch's queue: with vah264lpenc reinitializing after a
        # resize the source thread blocked for good (no frames, watchdog reconnect), see stream doc §8.
        queue_sink = queue.get_static_pad("sink")
        self._probes.append(
            (queue_sink, queue_sink.add_probe(Gst.PadProbeType.EVENT_UPSTREAM, _drop_reconfigure))
        )
        if settings.measure_encode_latency:
            rate_src = rate.get_static_pad("src")
            self._probes.append((rate_src, rate_src.add_probe(Gst.PadProbeType.BUFFER, self._on_rate_out)))

    @property
    def sink_pad(self) -> Gst.Pad:
        return self.bin.get_static_pad("sink")

    @property
    def src_pad(self) -> Gst.Pad:
        return self.bin.get_static_pad("src")

    # ---- runtime control (GLib thread) ---------------------------------------------------------------

    def set_caps(self, config: TrackConfig, source: SourceInfo | None) -> None:
        self.raw_caps.set_property("caps", raw_caps_for(config, source, self.encoder.raw_format))

    def set_bitrate(self, kbps: int) -> None:
        self.encoder.set_bitrate(self.encoder_elements, kbps)

    def hold_output(self) -> None:
        """Drop encoded frames before the payloader until release_output() and the next keyframe.

        Events still pass, so caps and segment are in place when frames start flowing.
        """
        if self._gate is None:
            self._gate = _OutputGate()
            self._gate_probe = self._gate_pad.add_probe(
                Gst.PadProbeType.BUFFER | Gst.PadProbeType.BUFFER_LIST, self._gate
            )

    def release_output(self) -> None:
        gate = self._gate
        if gate is None or not gate.holding:
            return
        gate.holding = False
        # The keyframe at the start of this branch was dropped while held. Ask for a new one instead of
        # waiting for the GOP (up to 2 s); the gate passes nothing before it. Encoders that ignore
        # force-key-unit (VA-API here) fall back to the next GOP keyframe.
        enc_src = self.encoder_elements[-1].get_static_pad("src")
        enc_src.send_event(GstVideo.video_event_new_upstream_force_key_unit(Gst.CLOCK_TIME_NONE, True, 0))

    def next_seqnum(self) -> int:
        """The sequence number the next track on the same slot must start at (SRTP replay window)."""
        return (self._pay.get_property("seqnum") + 1) & 0xFFFF

    def dispose(self) -> None:
        """Break the C-side reference cycle once the bin is out of the pipeline (and set to NULL).

        Each pad probe holds a bound method of this object, and this object holds the elements that own
        those pads. Python's GC cannot see through the probe closures, so without this the whole branch,
        x264 state included, stays alive forever (measured: ~0.35 MB per detached track).
        """
        for pad, probe_id in self._probes:
            pad.remove_probe(probe_id)
        self._probes.clear()
        if self._gate is not None and not self._gate.opened and self._gate_probe is not None:
            self._gate_pad.remove_probe(self._gate_probe)
        self._gate = self._gate_probe = None
        self._on_output_caps = None
        self._post = None

    def stats(self) -> dict[str, float]:
        lat = sorted(self.latencies_ms)
        return {
            "frames": self.counters.frames,
            "bytes": self.counters.bytes,
            "keyframes": self.counters.keyframes,
            "encode_latency_p50_ms": _pct(lat, 0.50),
            "encode_latency_p95_ms": _pct(lat, 0.95),
        }

    # ---- probes (streaming threads) -------------------------------------------------------------------

    def _on_rate_out(self, _pad: Gst.Pad, info: Gst.PadProbeInfo) -> Gst.PadProbeReturn:
        if len(self._in_flight) >= _MAX_IN_FLIGHT:
            # More frames queued than a zero-latency encoder can hold means the pairing lost sync
            # (e.g. an encoder that drops frames); restart it rather than report skewed numbers.
            self._in_flight.clear()
        self._in_flight.append(time.monotonic())
        return Gst.PadProbeReturn.OK

    def _on_encoded(self, _pad: Gst.Pad, info: Gst.PadProbeInfo) -> Gst.PadProbeReturn:
        buf = info.get_buffer()
        now = time.monotonic()
        c = self.counters
        c.frames += 1
        c.bytes += buf.get_size()
        c.last_out = now
        if not buf.has_flags(Gst.BufferFlags.DELTA_UNIT):
            c.keyframes += 1
        if self._in_flight:
            self.latencies_ms.append((now - self._in_flight.popleft()) * 1000)
        return Gst.PadProbeReturn.OK

    def _on_encoder_event(self, _pad: Gst.Pad, info: Gst.PadProbeInfo) -> Gst.PadProbeReturn:
        event = info.get_event()
        if event.type == Gst.EventType.CAPS:
            s = event.parse_caps().get_structure(0)
            ok_w, w = s.get_int("width")
            ok_h, h = s.get_int("height")
            ok_f, num, den = s.get_fraction("framerate")
            if ok_w and ok_h:
                # Caps events are rare (one per reconfigure), so posting them is not per-frame traffic.
                self._post(
                    self._on_output_caps, self.subscription_id, w, h, num if ok_f else 0, den if ok_f else 1
                )
        return Gst.PadProbeReturn.OK


class _OutputGate:
    """Streaming-thread half of TrackBin.hold_output: drops frames while held, then until a keyframe.

    Starting the stream on a P-frame is not just a delay: a decoder handed P-frames without the SPS/PPS
    that precede an IDR decodes them against whatever parameters it has. Measured with the FakeBrowser:
    the first frames of 3 of 4 bundled tracks came out at another track's size until the next IDR.
    A separate object, not a TrackBin method, so the probe does not hold the TrackBin (see dispose).
    """

    def __init__(self) -> None:
        self.holding = True  # written by the GLib thread; a bool store is atomic under the GIL
        self.opened = False

    def __call__(self, _pad: Gst.Pad, info: Gst.PadProbeInfo) -> Gst.PadProbeReturn:
        if self.holding:
            return Gst.PadProbeReturn.DROP
        buf = info.get_buffer()
        if buf is None:  # a buffer list: its first buffer starts the access unit
            buffers = info.get_buffer_list()
            buf = buffers.get(0) if buffers is not None and buffers.length() > 0 else None
        if buf is None or buf.has_flags(Gst.BufferFlags.DELTA_UNIT):
            return Gst.PadProbeReturn.DROP
        self.opened = True
        # REMOVE passes this keyframe on and takes the probe off the pad: no per-frame cost afterwards.
        return Gst.PadProbeReturn.REMOVE


def _drop_reconfigure(_pad: Gst.Pad, info: Gst.PadProbeInfo) -> Gst.PadProbeReturn:
    if info.get_event().type == Gst.EventType.RECONFIGURE:
        return Gst.PadProbeReturn.DROP
    return Gst.PadProbeReturn.OK


def raw_caps_for(config: TrackConfig, source: SourceInfo | None, raw_format: str = "I420") -> Gst.Caps:
    num, den = framerate_fraction(config.fps, source)
    return Gst.Caps.from_string(
        f"video/x-raw,format={raw_format},width={config.width},height={config.height},"
        f"framerate={num}/{den},pixel-aspect-ratio=1/1"
    )


def _pct(sorted_values: list[float], q: float) -> float | None:
    if not sorted_values:
        return None
    idx = min(len(sorted_values) - 1, int(q * len(sorted_values)))
    return round(sorted_values[idx], 2)


def _configure_rate(rate: Gst.Element) -> None:
    # Default (resampling) mode, not drop-only or averaging. Policy keeps the track fps <= the source fps,
    # so videorate mostly drops; a duplicate only fills an RTSP jitter hole, which keeps the encoder's
    # rate control on the nominal fps. Measured alternatives: drop-only derives its schedule from the
    # segment and let 20 fps through for a 15 fps track on MediaMTX streams; averaging only lands on
    # source/k rates (25 fps -> 12.5 fps for a 15 or 20 fps track).
    # max-duplication-time stops a camera outage (PTS gap) from being back-filled with a burst of copies
    # of the last frame when frames resume; the reconnect path relies on that.
    rate.set_property("max-duplication-time", _RATE_MAX_DUPLICATION_NS)
    # Never emit anything before the first real frame of a branch that joins mid-stream.
    rate.set_property("skip-to-first", True)


def _make(factory: str, name: str | None = None) -> Gst.Element:
    el = Gst.ElementFactory.make(factory, name)
    if el is None:
        raise RuntimeError(f"GStreamer element {factory!r} is not available")
    return el
