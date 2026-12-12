# ruff: noqa  -- throwaway M0 spike script, kept as evidence for docs §8; not production code.
"""Minimal in-process webrtcbin sender/receiver pair for the M0 spikes.

Single-threaded on purpose: the spike drives a GLib.MainLoop on the main thread and every webrtcbin
callback hops onto it with GLib.idle_add, the same rule the engine follows (threading doc §3.2 rule 4).
"""

import threading
import time
from collections import defaultdict

import gi

gi.require_version("Gst", "1.0")
gi.require_version("GstWebRTC", "1.0")
gi.require_version("GstSdp", "1.0")
from gi.repository import GLib, Gst, GstSdp, GstWebRTC  # noqa: E402

RTP_CAPS = "application/x-rtp,media=video,encoding-name=H264,payload={pt},clock-rate=90000{extra}"


def wait_for(loop_ctx: GLib.MainContext, predicate, timeout_s: float) -> bool:
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        loop_ctx.iteration(False)
        if predicate():
            return True
        time.sleep(0.002)
    return predicate()


def pump(loop_ctx: GLib.MainContext, seconds: float) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        loop_ctx.iteration(False)
        time.sleep(0.002)


class Receiver:
    """Browser stand-in: answers offers, decodes every incoming track into its own appsink per MID."""

    def __init__(self, pipe: Gst.Pipeline) -> None:
        self.pipe = pipe
        self.webrtc = Gst.ElementFactory.make("webrtcbin", "recv")
        self.webrtc.set_property("bundle-policy", GstWebRTC.WebRTCBundlePolicy.MAX_BUNDLE)
        pipe.add(self.webrtc)
        self.webrtc.connect("pad-added", self._on_pad_added)
        self.lock = threading.Lock()
        self.frames: dict[str, list[tuple[float, int, int]]] = defaultdict(list)
        self.sender = None

    def _on_pad_added(self, _w, pad):
        if pad.get_direction() != Gst.PadDirection.SRC:
            return
        # Block before hopping threads: a buffer pushed into an unlinked pad returns NOT_LINKED, which
        # stops the upstream nicesrc for good. Linking happens on the loop thread, then we unblock.
        probe = pad.add_probe(Gst.PadProbeType.BLOCK_DOWNSTREAM, lambda *_: Gst.PadProbeReturn.OK)
        GLib.idle_add(self._link_pad, pad, probe)

    def _link_pad(self, pad, probe):
        mid = pad.get_property("transceiver").get_property("mid")
        bin_ = Gst.parse_bin_from_description(
            "rtph264depay ! h264parse ! avdec_h264 ! appsink name=sink sync=false emit-signals=true max-buffers=2 drop=true",
            True,
        )
        self.pipe.add(bin_)
        sink = bin_.get_by_name("sink")
        sink.connect("new-sample", self._on_sample, mid)
        pad.link(bin_.get_static_pad("sink"))
        bin_.sync_state_with_parent()
        pad.remove_probe(probe)
        return GLib.SOURCE_REMOVE

    def _on_sample(self, sink, mid):
        sample = sink.emit("pull-sample")
        s = sample.get_caps().get_structure(0)
        with self.lock:
            self.frames[mid].append((time.monotonic(), s.get_value("width"), s.get_value("height")))
        return Gst.FlowReturn.OK

    def stats(self, mid: str, window_s: float = 2.0):
        now = time.monotonic()
        with self.lock:
            fr = [f for f in self.frames.get(mid, []) if f[0] >= now - window_s]
        if not fr:
            return 0.0, None
        return len(fr) / window_s, (fr[-1][1], fr[-1][2])

    # Signaling: the sender calls these
    def on_offer(self, sdp_text: str, done_cb) -> None:
        _, msg = GstSdp.SDPMessage.new_from_text(sdp_text)
        offer = GstWebRTC.WebRTCSessionDescription.new(GstWebRTC.WebRTCSDPType.OFFER, msg)

        def on_answer(promise):
            reply = promise.get_reply()
            text = reply.get_value("answer").sdp.as_text()
            GLib.idle_add(self._finish_answer, text, done_cb)

        def after_remote(_promise):
            GLib.idle_add(
                lambda: (
                    self.webrtc.emit("create-answer", None, Gst.Promise.new_with_change_func(on_answer)),
                    GLib.SOURCE_REMOVE,
                )[1]
            )

        self.webrtc.emit("set-remote-description", offer, Gst.Promise.new_with_change_func(after_remote))

    def _finish_answer(self, text, done_cb):
        _, msg = GstSdp.SDPMessage.new_from_text(text)
        answer = GstWebRTC.WebRTCSessionDescription.new(GstWebRTC.WebRTCSDPType.ANSWER, msg)
        self.webrtc.emit("set-local-description", answer, Gst.Promise.new())
        done_cb(text)
        return GLib.SOURCE_REMOVE


class Sender:
    def __init__(self, pipe: Gst.Pipeline, receiver: Receiver) -> None:
        self.pipe = pipe
        self.receiver = receiver
        self.webrtc = Gst.ElementFactory.make("webrtcbin", "send")
        self.webrtc.set_property("bundle-policy", GstWebRTC.WebRTCBundlePolicy.MAX_BUNDLE)
        pipe.add(self.webrtc)
        self.offers: list[str] = []
        self.answers: list[str] = []
        self.negotiating = False
        self.dirty = False
        self.webrtc.connect("on-negotiation-needed", lambda _w: GLib.idle_add(self._negotiate))
        self.webrtc.connect("on-ice-candidate", self._on_ice)
        receiver.webrtc.connect(
            "on-ice-candidate",
            lambda _w, m, c: GLib.idle_add(
                lambda: (self.webrtc.emit("add-ice-candidate", m, c), GLib.SOURCE_REMOVE)[1]
            ),
        )

    def _on_ice(self, _w, mline, cand):
        GLib.idle_add(
            lambda: (self.receiver.webrtc.emit("add-ice-candidate", mline, cand), GLib.SOURCE_REMOVE)[1]
        )

    def _negotiate(self):
        if self.negotiating:
            self.dirty = True
            return GLib.SOURCE_REMOVE
        self.negotiating = True
        self.dirty = False

        def on_offer(promise):
            # The reply (and the SDP it owns) dies with the promise: copy the text before hopping threads.
            reply = promise.get_reply()
            if reply is None or reply.has_field("error"):
                print("create-offer failed:", reply.get_value("error") if reply else "no reply")
                return
            text = reply.get_value("offer").sdp.as_text()
            GLib.idle_add(self._set_offer, text)

        self.webrtc.emit("create-offer", None, Gst.Promise.new_with_change_func(on_offer))
        return GLib.SOURCE_REMOVE

    def _set_offer(self, text):
        _, msg = GstSdp.SDPMessage.new_from_text(text)
        offer = GstWebRTC.WebRTCSessionDescription.new(GstWebRTC.WebRTCSDPType.OFFER, msg)
        self.webrtc.emit("set-local-description", offer, Gst.Promise.new())
        self.offers.append(text)
        self.receiver.on_offer(text, self._on_answer)
        return GLib.SOURCE_REMOVE

    def _on_answer(self, sdp_text):
        _, msg = GstSdp.SDPMessage.new_from_text(sdp_text)
        answer = GstWebRTC.WebRTCSessionDescription.new(GstWebRTC.WebRTCSDPType.ANSWER, msg)
        self.answers.append(sdp_text)

        def done(_p):
            def fin():
                self.negotiating = False
                if self.dirty:
                    self._negotiate()
                return GLib.SOURCE_REMOVE

            GLib.idle_add(fin)

        self.webrtc.emit("set-remote-description", answer, Gst.Promise.new_with_change_func(done))

    def add_track(self, desc: str, pt: int = 96):
        """desc: a bin description ending in an RTP H264 payloader (ghost src pad)."""
        bin_ = Gst.parse_bin_from_description(desc, True)
        self.pipe.add(bin_)
        pad = self.webrtc.request_pad_simple("sink_%u")
        trans = pad.get_property("transceiver")
        trans.set_property("direction", GstWebRTC.WebRTCRTPTransceiverDirection.SENDONLY)
        assert bin_.get_static_pad("src").link(pad) == Gst.PadLinkReturn.OK
        bin_.sync_state_with_parent()
        return bin_, pad

    def mids(self):
        out = []
        i = 0
        while True:
            t = self.webrtc.emit("get-transceiver", i)
            if t is None:
                break
            out.append(
                (
                    t.get_property("mid"),
                    t.get_property("direction").value_nick,
                    t.get_property("current-direction").value_nick,
                )
            )
            i += 1
        return out


def m_lines(sdp_text: str) -> list[str]:
    lines = []
    cur = None
    for line in sdp_text.splitlines():
        if line.startswith("m="):
            cur = [line]
            lines.append(cur)
        elif cur is not None and (
            line.startswith("a=mid")
            or line.startswith("a=sendonly")
            or line.startswith("a=inactive")
            or line.startswith("a=recvonly")
            or line.startswith("a=sendrecv")
            or "profile-level-id" in line
        ):
            cur.append(line)
    return [" | ".join(x) for x in lines]


def track_desc(
    pattern: str, w: int, h: int, fps: int, pt: int = 96, extra_enc: str = "", rtp_extra: str = ""
) -> str:
    return (
        f"videotestsrc is-live=true pattern={pattern} ! video/x-raw,width={w},height={h},framerate={fps}/1 "
        f"! queue leaky=downstream max-size-buffers=2 max-size-bytes=0 max-size-time=0 "
        f"! videorate drop-only=true ! videoconvertscale ! capsfilter name=cf caps-change-mode=delayed "
        f'caps="video/x-raw,format=I420,width={w},height={h},framerate={fps}/1" '
        f"! x264enc tune=zerolatency speed-preset=ultrafast threads=2 key-int-max={2 * fps} bitrate=800 {extra_enc} "
        f"! video/x-h264,profile=constrained-baseline ! h264parse ! video/x-h264,alignment=au,stream-format=byte-stream "
        f'! rtph264pay name=pay config-interval=-1 aggregate-mode=zero-latency pt={pt} ! capsfilter caps="{RTP_CAPS.format(pt=pt, extra=rtp_extra)}"'
    )
