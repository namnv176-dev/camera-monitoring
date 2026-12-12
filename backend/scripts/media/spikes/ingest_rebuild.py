# ruff: noqa  -- throwaway M0 spike script, kept as evidence for docs §8; not production code.
"""T0.4: rebuild the ingest chain in front of a persistent raw tee while a WebRTC track keeps running.

Ingest variants: videotestsrc (synthetic) and rtspsrc (MediaMTX). After the swap we measure: time until
the receiver gets frames again, PTS regressions at the payloader input (encoder output), new offers.
"""

import sys
import time
import gi

gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst  # noqa: E402
from loopback import Receiver, Sender, pump, wait_for  # noqa: E402

PLID = ",profile-level-id=(string)42e028,packetization-mode=(string)1"
RTSP = sys.argv[1] if len(sys.argv) > 1 else "rtsp://127.0.0.1:8554/door"


def make_ingest(kind: str) -> Gst.Bin:
    if kind == "test":
        desc = 'videotestsrc is-live=true pattern=ball ! capsfilter caps="video/x-raw,width=1280,height=720,framerate=25/1"'
        return Gst.parse_bin_from_description(desc, True)
    b = Gst.Bin.new(None)
    src = Gst.ElementFactory.make("rtspsrc")
    src.set_property("location", RTSP)
    src.set_property("protocols", "tcp")
    src.set_property("latency", 200)
    rest = Gst.parse_bin_from_description("rtph264depay ! h264parse ! avdec_h264", True)
    b.add(src)
    b.add(rest)
    ghost = Gst.GhostPad.new_no_target("src", Gst.PadDirection.SRC)
    b.add_pad(ghost)
    ghost.set_target(rest.get_static_pad("src"))
    sinkpad = rest.get_static_pad("sink")

    def on_pad(_s, pad):
        caps = pad.get_current_caps() or pad.query_caps(None)
        st = caps.get_structure(0)
        if st.get_string("media") != "video" or sinkpad.is_linked():
            return
        probe = pad.add_probe(Gst.PadProbeType.BLOCK_DOWNSTREAM, lambda *_: Gst.PadProbeReturn.OK)

        def link():
            pad.link(sinkpad)
            pad.remove_probe(probe)
            return GLib.SOURCE_REMOVE

        GLib.idle_add(link)

    src.connect("pad-added", on_pad)
    return b


def run(kind: str) -> None:
    print(f"=== ingest={kind}")
    pipe = Gst.Pipeline.new("p")
    recv = Receiver(pipe)
    send = Sender(pipe, recv)
    tee = Gst.ElementFactory.make("tee")
    tee.set_property("allow-not-linked", True)
    pipe.add(tee)
    track = Gst.parse_bin_from_description(
        "queue leaky=downstream max-size-buffers=2 max-size-bytes=0 max-size-time=0 ! videorate drop-only=true "
        '! videoconvertscale ! capsfilter caps-change-mode=delayed caps="video/x-raw,format=I420,width=640,height=360,framerate=10/1" '
        "! x264enc name=enc tune=zerolatency speed-preset=ultrafast threads=2 key-int-max=20 bitrate=600 "
        "! video/x-h264,profile=constrained-baseline ! h264parse ! video/x-h264,alignment=au,stream-format=byte-stream "
        f'! rtph264pay config-interval=-1 aggregate-mode=zero-latency pt=96 ! capsfilter caps="application/x-rtp,media=video,encoding-name=H264,payload=96,clock-rate=90000{PLID}"',
        True,
    )
    pipe.add(track)
    tee.request_pad_simple("src_%u").link(track.get_static_pad("sink"))
    wpad = send.webrtc.request_pad_simple("sink_%u")
    track.get_static_pad("src").link(wpad)
    ing = make_ingest(kind)
    pipe.add(ing)
    ing.get_static_pad("src").link(tee.get_static_pad("sink"))
    regressions = [0]
    last = [None]

    def pts_probe(_p, info):
        pts = info.get_buffer().pts
        if last[0] is not None and pts != Gst.CLOCK_TIME_NONE and pts < last[0]:
            regressions[0] += 1
        last[0] = pts
        return Gst.PadProbeReturn.OK

    track.get_by_name("enc").get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, pts_probe)
    pipe.set_state(Gst.State.PLAYING)
    ok = wait_for(ctx, lambda: len(recv.frames) == 1 and len(next(iter(recv.frames.values()))) > 3, 15)
    pump(ctx, 2)
    mid = next(iter(recv.frames)) if recv.frames else None
    print(f"  initial: flowing={ok} fps={recv.stats(mid)[0] if mid else 0:.1f}")
    for i in range(3):
        # Rebuild: NULL the old ingest (no EOS so the tee/tracks never see end-of-stream), replace it.
        n_offers = len(send.offers)
        old = ing
        old.get_static_pad("src").unlink(tee.get_static_pad("sink"))
        old.set_state(Gst.State.NULL)
        pipe.remove(old)
        gap_start = time.monotonic()
        pump(ctx, 1.0)
        ing = make_ingest(kind)
        pipe.add(ing)
        ing.get_static_pad("src").link(tee.get_static_pad("sink"))
        ing.sync_state_with_parent()
        t0 = time.monotonic()

        def resumed():
            with recv.lock:
                fr = recv.frames.get(mid, [])
                return bool(fr) and fr[-1][0] > t0

        got = wait_for(ctx, resumed, 10)
        pump(ctx, 2)
        print(
            f"  rebuild {i}: resumed={got} after {(time.monotonic() - t0 - 2) * 1000:.0f}ms (since new ingest), "
            f"fps={recv.stats(mid)[0]:.1f} pts_regressions={regressions[0]} new_offers={len(send.offers) - n_offers}"
        )
    errs = 0
    bus = pipe.get_bus()
    while m := bus.pop_filtered(Gst.MessageType.ERROR):
        errs += 1
        print("  BUS ERROR", m.parse_error()[1][:300])
    print(f"  bus errors: {errs}")
    pipe.set_state(Gst.State.NULL)


if __name__ == "__main__":
    Gst.init(None)
    ctx = GLib.MainContext.default()
    run("test")
    run("rtsp")
