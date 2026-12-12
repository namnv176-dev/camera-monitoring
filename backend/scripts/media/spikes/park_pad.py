# ruff: noqa  -- throwaway M0 spike script, kept as evidence for docs §8; not production code.
"""T0.3 alternative: keep the webrtcbin sink pad, unlink the TrackBin, park the transceiver inactive,
then link a new TrackBin into the same pad. Measures m-line count, frames on the reused MID, SSRC."""

import time
import gi

gi.require_version("Gst", "1.0")
gi.require_version("GstWebRTC", "1.0")
from gi.repository import GLib, Gst, GstWebRTC  # noqa: E402
from loopback import Receiver, Sender, pump, track_desc, wait_for  # noqa: E402

PLID = ",profile-level-id=(string)42e028,packetization-mode=(string)1"
Gst.init(None)
ctx = GLib.MainContext.default()
pipe = Gst.Pipeline.new("spike")
recv = Receiver(pipe)
send = Sender(pipe, recv)
pipe.set_state(Gst.State.PLAYING)
b0, p0 = send.add_track(track_desc("ball", 640, 360, 15, rtp_extra=PLID))
b1, p1 = send.add_track(track_desc("smpte", 320, 240, 10, rtp_extra=PLID))
wait_for(ctx, lambda: len(recv.frames) == 2, 10)
pump(ctx, 2)
t1 = p1.get_property("transceiver")
mid1 = t1.get_property("mid")
ssrc_before = [l for l in send.offers[-1].splitlines() if l.startswith("a=ssrc") and "cname" in l]
for cycle in range(3):
    # park
    blk = b1.get_static_pad("src")
    b1.set_state(Gst.State.NULL)
    blk.unlink(p1)
    pipe.remove(b1)
    t1.set_property("direction", GstWebRTC.WebRTCRTPTransceiverDirection.INACTIVE)
    n = len(send.offers)
    send._negotiate()
    wait_for(ctx, lambda: len(send.offers) > n and not send.negotiating, 5)
    pump(ctx, 1.5)
    parked_fps = recv.stats(mid1, 1.0)[0]
    # reuse with a different config
    w, h, fps = [(426, 240, 5), (640, 360, 15), (320, 180, 10)][cycle]
    b1 = Gst.parse_bin_from_description(track_desc("snow", w, h, fps, rtp_extra=PLID), True)
    pipe.add(b1)
    res = b1.get_static_pad("src").link(p1)
    b1.sync_state_with_parent()
    t1.set_property("direction", GstWebRTC.WebRTCRTPTransceiverDirection.SENDONLY)
    n = len(send.offers)
    t0 = time.monotonic()
    send._negotiate()
    wait_for(ctx, lambda: len(send.offers) > n and not send.negotiating, 5)
    got = wait_for(ctx, lambda: recv.stats(mid1, 0.3)[1] == (w, h), 5)
    ttff = (time.monotonic() - t0) * 1000
    pump(ctx, 2.5)
    m_count = sum(1 for l in send.offers[-1].splitlines() if l.startswith("m="))
    ssrc_now = [l for l in send.offers[-1].splitlines() if l.startswith("a=ssrc") and "cname" in l]
    print(
        f"cycle {cycle}: link={res.value_nick} parked fps={parked_fps:.1f} reused mid={t1.get_property('mid')} "
        f"first new frame={got} in {ttff:.0f}ms fps={recv.stats(mid1)[0]:.1f}/{fps} size={recv.stats(mid1)[1]} "
        f"m-lines={m_count} recv pads={len(recv.frames)} other fps={recv.stats('video0')[0]:.1f}"
    )
print("ssrc before:", ssrc_before)
print("ssrc after :", ssrc_now)
errs = 0
bus = pipe.get_bus()
while m := bus.pop_filtered(Gst.MessageType.ERROR):
    errs += 1
    print("BUS ERROR", m.parse_error()[1][:300])
print("bus errors:", errs)
pipe.set_state(Gst.State.NULL)
