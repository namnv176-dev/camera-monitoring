"""FakeBrowser: an in-process webrtcbin receiver standing in for the browser (plan T1.4).

It plugs into MediaService as its `signal_router`, answers every offer, trickles ICE back and decodes each
incoming track into its own appsink, keyed by MID. All numbers the media tests assert come from here:
time to first frame, FPS, size and bitrate per MID.

FPS is computed from buffer PTS spans, not arrival times: the receiver's jitter buffer delivers in
bursts, which distorts wall-clock windows (docs §8 validation notes).

Graph work runs on the GLib thread (the bridge's thread iterates the default context), like the engine;
results that must reach MediaService hop back to asyncio with call_soon_threadsafe.
"""

import asyncio
import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass

import gi

gi.require_version("Gst", "1.0")
gi.require_version("GstWebRTC", "1.0")
gi.require_version("GstSdp", "1.0")
from gi.repository import GLib, Gst, GstSdp, GstWebRTC  # noqa: E402

from app.media.events import IceCandidateEvent, SdpOfferEvent  # noqa: E402

RETAIN_S = 60.0


def _push(buf: deque, item: object, now: float, ts: Callable[[object], float]) -> None:
    buf.append(item)
    while ts(buf[0]) < now - RETAIN_S:
        buf.popleft()


@dataclass(slots=True)
class Frame:
    arrival: float
    pts: int
    width: int
    height: int


class ReceiverPeer:
    """One browser RTCPeerConnection (one session)."""

    def __init__(self, browser: "FakeBrowser", session_id: str) -> None:
        self.browser = browser
        self.session_id = session_id
        self.pipeline = Gst.Pipeline.new(f"browser-{session_id}")
        self.webrtc = Gst.ElementFactory.make("webrtcbin")
        self.webrtc.set_property("bundle-policy", GstWebRTC.WebRTCBundlePolicy.MAX_BUNDLE)
        self.pipeline.add(self.webrtc)
        self.webrtc.connect("pad-added", self._on_pad_added)
        self.webrtc.connect("on-ice-candidate", self._on_ice)
        self.lock = threading.Lock()
        # Bounded to the last RETAIN_S seconds: every query looks back seconds, and unbounded per-packet
        # history (~1000 RTP packets/s for 8 tracks) grew the soak's RSS by ~70 MB in 10 min, which the
        # RSS criterion then blamed on the engine. Totals are kept as plain counters.
        self.frames: dict[str, deque[Frame]] = defaultdict(deque)
        self.rtp_bytes: dict[str, deque[tuple[float, int]]] = defaultdict(deque)
        self.frame_totals: dict[str, int] = defaultdict(int)
        self.offers: list[SdpOfferEvent] = []
        self.answers = 0
        self.answer_texts: list[str] = []
        self.answer_times: list[float] = []  # monotonic time each answer was sent to the server
        self.src_pads = 0
        # Receiver-side errors (e.g. a demux returning not-linked) silently stop all media of the session;
        # recording them makes such a stall visible in the test instead of looking like a sender problem.
        self.bus_errors: list[str] = []
        bus = self.pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message::error", self._on_bus_error)
        bus.connect("message::warning", self._on_bus_error)
        self.pipeline.set_state(Gst.State.PLAYING)

    def _on_bus_error(self, _bus: Gst.Bus, msg: Gst.Message) -> None:
        err, debug = msg.parse_error() if msg.type == Gst.MessageType.ERROR else msg.parse_warning()
        self.bus_errors.append(f"{msg.src.get_name() if msg.src else '?'}: {err.message} | {debug}")

    # ---- media ------------------------------------------------------------------------------------------

    def _on_pad_added(self, _w: Gst.Element, pad: Gst.Pad) -> None:
        if pad.get_direction() != Gst.PadDirection.SRC:
            return
        probe = pad.add_probe(Gst.PadProbeType.BLOCK_DOWNSTREAM, lambda *_: Gst.PadProbeReturn.OK)
        GLib.idle_add(self._link, pad, probe)

    def _link(self, pad: Gst.Pad, probe: int) -> bool:
        mid = pad.get_property("transceiver").get_property("mid")
        bin_ = Gst.parse_bin_from_description(
            "rtph264depay name=depay ! h264parse ! avdec_h264 "
            "! appsink name=sink sync=false emit-signals=true max-buffers=4 drop=true",
            True,
        )
        self.pipeline.add(bin_)
        bin_.get_by_name("sink").connect("new-sample", self._on_sample, mid)
        bin_.get_by_name("depay").get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER, self._on_rtp, mid)
        pad.link(bin_.get_static_pad("sink"))
        bin_.sync_state_with_parent()
        pad.remove_probe(probe)
        self.src_pads += 1
        return GLib.SOURCE_REMOVE

    def _on_sample(self, sink: Gst.Element, mid: str) -> Gst.FlowReturn:
        sample = sink.emit("pull-sample")
        s = sample.get_caps().get_structure(0)
        frame = Frame(time.monotonic(), sample.get_buffer().pts, s.get_value("width"), s.get_value("height"))
        with self.lock:
            _push(self.frames[mid], frame, frame.arrival, lambda f: f.arrival)
            self.frame_totals[mid] += 1
        return Gst.FlowReturn.OK

    def _on_rtp(self, _pad: Gst.Pad, info: Gst.PadProbeInfo, mid: str) -> Gst.PadProbeReturn:
        now = time.monotonic()
        with self.lock:
            _push(self.rtp_bytes[mid], (now, info.get_buffer().get_size()), now, lambda r: r[0])
        return Gst.PadProbeReturn.OK

    # ---- measurements -------------------------------------------------------------------------------------

    def fps(self, mid: str, window_s: float = 2.0) -> float:
        now = time.monotonic()
        with self.lock:
            fr = [f for f in self.frames.get(mid, []) if f.arrival >= now - window_s]
        if len(fr) < 2:
            return 0.0
        span = (fr[-1].pts - fr[0].pts) / Gst.SECOND
        return (len(fr) - 1) / span if span > 0 else 0.0

    def size(self, mid: str) -> tuple[int, int] | None:
        with self.lock:
            fr = self.frames.get(mid)
            return (fr[-1].width, fr[-1].height) if fr else None

    def kbps(self, mid: str, window_s: float = 5.0) -> float:
        now = time.monotonic()
        with self.lock:
            total = sum(n for t, n in self.rtp_bytes.get(mid, []) if t >= now - window_s)
        return total * 8 / 1000 / window_s

    def frame_count(self, mid: str) -> int:
        with self.lock:
            return self.frame_totals.get(mid, 0)

    def max_gap(self, mid: str, since: float) -> float:
        """Longest silence between consecutive frames of `mid` after `since` (and up to now)."""
        with self.lock:
            times = [f.arrival for f in self.frames.get(mid, []) if f.arrival >= since]
        times.append(time.monotonic())
        return max((b - a for a, b in zip([since, *times], times, strict=False)), default=0.0)

    def last_arrival(self, mid: str) -> float:
        with self.lock:
            fr = self.frames.get(mid)
            return fr[-1].arrival if fr else 0.0

    def first_frame_after(self, mid: str, t: float, size: tuple[int, int] | None = None) -> float | None:
        with self.lock:
            for f in self.frames.get(mid, []):
                if f.arrival >= t and (size is None or (f.width, f.height) == size):
                    return f.arrival
        return None

    def mids(self) -> list[str | None]:
        out, i = [], 0
        while (t := self.webrtc.emit("get-transceiver", i)) is not None:
            out.append(t.get_property("mid"))
            i += 1
        return out

    # ---- signaling (GLib thread) ------------------------------------------------------------------------

    def handle_offer(self, event: SdpOfferEvent) -> None:
        self.offers.append(event)
        _, msg = GstSdp.SDPMessage.new_from_text(event.sdp)
        offer = GstWebRTC.WebRTCSessionDescription.new(GstWebRTC.WebRTCSDPType.OFFER, msg)
        promise = Gst.Promise.new_with_change_func(self._after_remote, event.negotiation_revision)
        self.webrtc.emit("set-remote-description", offer, promise)

    def _after_remote(self, _p: Gst.Promise, revision: int) -> None:
        GLib.idle_add(self._create_answer, revision)

    def _create_answer(self, revision: int) -> bool:
        self._browser_like_rtcp()
        promise = Gst.Promise.new_with_change_func(self._on_answer, revision)
        self.webrtc.emit("create-answer", None, promise)
        return GLib.SOURCE_REMOVE

    def _browser_like_rtcp(self) -> None:
        # rtpsession's default RTCP minimum interval is 5 s; Chrome/Firefox send receiver reports about
        # every second (plus transport-cc feedback). The server's liveness check is tuned to browsers.
        rtpbin = self.webrtc.get_by_name("rtpbin")
        session = rtpbin.emit("get-internal-session", 0) if rtpbin is not None else None
        if session is not None:
            session.set_property("rtcp-min-interval", Gst.SECOND)

    def _on_answer(self, promise: Gst.Promise, revision: int) -> None:
        # Keep the reply referenced while reading it: a temporary GstStructure wrapper can be freed under
        # the boxed value still being read (segfault seen with the chained expression).
        reply = promise.get_reply()
        if reply is None or reply.has_field("error"):
            self.browser.errors.append(RuntimeError(f"create-answer failed: {reply}"))
            return
        answer = reply.get_value("answer")
        text = answer.sdp.as_text()
        GLib.idle_add(self._set_local_answer, text, revision)

    def _set_local_answer(self, text: str, revision: int) -> bool:
        _, msg = GstSdp.SDPMessage.new_from_text(text)
        answer = GstWebRTC.WebRTCSessionDescription.new(GstWebRTC.WebRTCSDPType.ANSWER, msg)
        self.webrtc.emit("set-local-description", answer, Gst.Promise.new())
        self.answers += 1
        self.answer_texts.append(text)
        self.answer_times.append(time.monotonic())
        if self.browser.auto_answer:
            self.browser.to_service("apply_answer", self.session_id, text, revision)
        return GLib.SOURCE_REMOVE

    def _on_ice(self, _w: Gst.Element, mline: int, candidate: str) -> None:
        if self.browser.ice_enabled:
            self.browser.to_service("add_ice", self.session_id, mline, candidate)

    def add_ice(self, mline: int, candidate: str) -> bool:
        self.webrtc.emit("add-ice-candidate", mline, candidate)
        return GLib.SOURCE_REMOVE

    def close(self) -> None:
        self.pipeline.set_state(Gst.State.NULL)


class FakeBrowser:
    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self.service = None  # set after MediaService is constructed (router is a constructor argument)
        self.peers: dict[str, ReceiverPeer] = {}
        self.auto_answer = True
        # False: answer offers but exchange no ICE candidates in either direction, so the peer connection
        # never reaches DTLS. Models a browser that left (tab closed, WS reconnect) mid-handshake.
        self.ice_enabled = True
        self.errors: list[BaseException] = []

    async def route(self, event: object) -> None:
        """MediaService signal_router: deliver server signaling to the right peer on the GLib thread."""
        if isinstance(event, SdpOfferEvent):
            GLib.idle_add(self._offer, event)
        elif isinstance(event, IceCandidateEvent) and self.ice_enabled:
            GLib.idle_add(self._ice, event)
        # Track/session state is routed too (it reaches the browser in production); the tests read it
        # from the event tap instead.

    def _offer(self, event: SdpOfferEvent) -> bool:
        peer = self.peers.get(event.session_id)
        if peer is None:
            peer = self.peers[event.session_id] = ReceiverPeer(self, event.session_id)
        peer.handle_offer(event)
        return GLib.SOURCE_REMOVE

    def _ice(self, event: IceCandidateEvent) -> bool:
        peer = self.peers.get(event.session_id)
        if peer is not None:
            peer.add_ice(event.mline_index, event.candidate)
        return GLib.SOURCE_REMOVE

    def to_service(self, method: str, *args: object) -> None:
        def schedule() -> None:
            task = self.loop.create_task(getattr(self.service, method)(*args))
            task.add_done_callback(self._record_error)

        self.loop.call_soon_threadsafe(schedule)

    def _record_error(self, task: asyncio.Task) -> None:
        if not task.cancelled() and task.exception() is not None:
            self.errors.append(task.exception())

    def peer(self, session_id: str) -> ReceiverPeer:
        return self.peers[session_id]

    def close(self) -> None:
        for peer in self.peers.values():
            peer.close()
