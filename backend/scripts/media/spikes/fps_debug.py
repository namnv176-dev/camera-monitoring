# ruff: noqa  -- throwaway M0 spike script, kept as evidence for docs §8; not production code.
import sys, time, threading
import gi

gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst
import ingest_rebuild

ingest_rebuild.RTSP = "rtsp://127.0.0.1:8554/door"
from ingest_rebuild import make_ingest  # noqa

Gst.init(None)
ctx = GLib.MainContext.default()
kind = sys.argv[1]
pipe = Gst.Pipeline.new("p")
tee = Gst.ElementFactory.make("tee")
tee.set_property("allow-not-linked", True)
pipe.add(tee)
track = Gst.parse_bin_from_description(
    "queue name=q leaky=downstream max-size-buffers=2 max-size-bytes=0 max-size-time=0 ! videorate name=vr drop-only=true "
    '! videoconvertscale ! capsfilter caps-change-mode=delayed caps="video/x-raw,format=I420,width=640,height=360,framerate=10/1" '
    "! x264enc name=enc tune=zerolatency speed-preset=ultrafast threads=2 key-int-max=20 bitrate=600 ! fakesink sync=false",
    True,
)
pipe.add(track)
print("link", tee.request_pad_simple("src_%u").link(track.get_static_pad("sink")))
ing = make_ingest(kind)
pipe.add(ing)
ing.get_static_pad("src").link(tee.get_static_pad("sink"))
counts = {"in": [], "vr": [], "enc": []}
lock = threading.Lock()


def mk(key):
    def cb(_p, info):
        with lock:
            counts[key].append((time.monotonic(), info.get_buffer().pts))
        return Gst.PadProbeReturn.OK

    return cb


tee.get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER, mk("in"))
track.get_by_name("vr").get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, mk("vr"))
track.get_by_name("enc").get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, mk("enc"))
pipe.set_state(Gst.State.PLAYING)


def report(tag):
    now = time.monotonic()
    with lock:
        r = {k: len([x for x in v if x[0] >= now - 2]) / 2 for k, v in counts.items()}
        last = counts["vr"][-4:]
    print(
        tag,
        r,
        "vr pts deltas ms:",
        [round((b[1] - a[1]) / 1e6) for a, b in zip(last, last[1:])],
        "qos/vr dropped:",
        track.get_by_name("vr").get_property("drop"),
        "dup:",
        track.get_by_name("vr").get_property("duplicate"),
    )


end = time.monotonic() + 8
while time.monotonic() < end:
    ctx.iteration(False)
    time.sleep(0.002)
report("before")
ing.get_static_pad("src").unlink(tee.get_static_pad("sink"))
ing.set_state(Gst.State.NULL)
pipe.remove(ing)
ing = make_ingest(kind)
pipe.add(ing)
ing.get_static_pad("src").link(tee.get_static_pad("sink"))
ing.sync_state_with_parent()
end = time.monotonic() + 8
while time.monotonic() < end:
    ctx.iteration(False)
    time.sleep(0.002)
report("after ")
pipe.set_state(Gst.State.NULL)
