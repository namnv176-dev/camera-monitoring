# ruff: noqa  -- throwaway M0 spike script, kept as evidence for docs §8; not production code.
"""T0.3 (reuse) + T0.5 (resize) follow-up spike."""

import sys
import gi

gi.require_version("Gst", "1.0")
gi.require_version("GstWebRTC", "1.0")
from gi.repository import GLib, Gst, GstWebRTC  # noqa: E402
from loopback import Receiver, Sender, pump, track_desc, wait_for  # noqa: E402

PLID = ",profile-level-id=(string)42e028,packetization-mode=(string)1"


def setup():
    pipe = Gst.Pipeline.new("spike")
    recv = Receiver(pipe)
    send = Sender(pipe, recv)
    pipe.set_state(Gst.State.PLAYING)
    return pipe, send, recv


def reuse(ctx):
    print("=== T0.3 reuse a released transceiver by requesting the same sink pad name")
    pipe, send, recv = setup()
    b0, p0 = send.add_track(track_desc("ball", 640, 360, 15, rtp_extra=PLID))
    b1, p1 = send.add_track(track_desc("smpte", 320, 240, 10, rtp_extra=PLID))
    wait_for(ctx, lambda: len(recv.frames) == 2, 10)
    pump(ctx, 2)
    t1 = p1.get_property("transceiver")
    name1 = p1.get_name()
    print(
        f"  before: pads={p0.get_name()},{name1} mids={send.mids()} recv fps={ {m: recv.stats(m)[0] for m in recv.frames} }"
    )
    # Park: unlink/release the pad, set the transceiver inactive, renegotiate.
    b1.set_state(Gst.State.NULL)
    b1.get_static_pad("src").unlink(p1)
    send.webrtc.release_request_pad(p1)
    pipe.remove(b1)
    t1.set_property("direction", GstWebRTC.WebRTCRTPTransceiverDirection.INACTIVE)
    n = len(send.offers)
    send._negotiate()
    wait_for(ctx, lambda: len(send.offers) > n and not send.negotiating, 5)
    print(
        f"  parked: mids={send.mids()} offer m-lines={[l for l in send.offers[-1].splitlines() if l.startswith(('m=', 'a=inactive', 'a=sendonly'))]}"
    )
    # Reuse: request the same pad name, expect the same transceiver back.
    bin_ = Gst.parse_bin_from_description(track_desc("snow", 320, 180, 5, rtp_extra=PLID), True)
    pipe.add(bin_)
    p_new = send.webrtc.request_pad_simple(name1)
    t_new = p_new.get_property("transceiver") if p_new else None
    print(
        f"  re-request {name1}: pad={p_new.get_name() if p_new else None} same transceiver={t_new is t1} mid={t_new.get_property('mid') if t_new else None}"
    )
    if p_new is None:
        pipe.set_state(Gst.State.NULL)
        return
    t_new.set_property("direction", GstWebRTC.WebRTCRTPTransceiverDirection.SENDONLY)
    bin_.get_static_pad("src").link(p_new)
    bin_.sync_state_with_parent()
    n = len(send.offers)
    send._negotiate()
    wait_for(ctx, lambda: len(send.offers) > n and not send.negotiating, 5)
    recv_before = len(recv.frames)
    pump(ctx, 3)
    print(
        f"  reused: mids={send.mids()} m-lines={sum(1 for l in send.offers[-1].splitlines() if l.startswith('m='))} "
        f"recv fps={ {m: round(recv.stats(m)[0], 1) for m in recv.frames} } recv new pads={len(recv.frames) - recv_before}"
    )
    pipe.set_state(Gst.State.NULL)


def resize(ctx):
    print("=== T0.5 resolution/fps change through webrtcbin (source 1920x1080@30)")
    pipe, send, recv = setup()
    desc = track_desc("ball", 640, 360, 15, rtp_extra=PLID).replace(
        "video/x-raw,width=640,height=360,framerate=15/1 ",
        "video/x-raw,width=1920,height=1080,framerate=30/1 ",
        1,
    )
    b, p = send.add_track(desc)
    wait_for(ctx, lambda: len(recv.frames) == 1, 10)
    mid = p.get_property("transceiver").get_property("mid")
    pump(ctx, 2)
    print(f"  start: {recv.stats(mid)}")
    n = len(send.offers)
    cf = b.get_by_name("cf")
    for w, h, fps in ((1920, 1080, 30), (1280, 720, 15), (426, 240, 5)):
        cf.set_property(
            "caps", Gst.Caps.from_string(f"video/x-raw,format=I420,width={w},height={h},framerate={fps}/1")
        )
        import time

        t0 = time.monotonic()
        got = wait_for(ctx, lambda: recv.stats(mid, 0.3)[1] == (w, h), 3)
        lat = (time.monotonic() - t0) * 1000
        pump(ctx, 3)
        fps_m, size = recv.stats(mid, 2.0)
        print(
            f"  -> {w}x{h}@{fps}: new size seen={got} after {lat:.0f}ms, measured fps={fps_m:.1f} size={size}"
        )
    print(f"  renegotiations during resize: {len(send.offers) - n}")
    bus = pipe.get_bus()
    errs = 0
    while m := bus.pop_filtered(Gst.MessageType.ERROR):
        errs += 1
        print("  BUS ERROR", m.parse_error()[1][:200])
    print(f"  bus errors: {errs}")
    pipe.set_state(Gst.State.NULL)


Gst.init(None)
ctx = GLib.MainContext.default()
reuse(ctx)
resize(ctx)
