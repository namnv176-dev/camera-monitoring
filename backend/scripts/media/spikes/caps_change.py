# ruff: noqa  -- throwaway M0 spike script, kept as evidence for docs §8; not production code.
"""T0.2 spike: does x264enc reinitialize when the capsfilter in front of it changes mid-stream?

Pipeline: videotestsrc(live 1280x720@30) -> videorate drop-only -> videoconvertscale -> capsfilter
          -> x264enc -> h264parse -> [probe] -> avdec_h264 -> appsink
Steps: 640x360@5 -> 1280x720@15 -> 426x240@30, 3 s each, for each capsfilter caps-change-mode.

Measures per step: not-negotiated/bus errors, latency from set_property(caps) to the first decoded
frame with the new size, whether the first encoded buffer after the change is a keyframe, and the
decoded FPS over the last 2 s of the step.
"""

import sys
import threading
import time

import gi

gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst  # noqa: E402

STEPS = [(640, 360, 5), (1280, 720, 15), (426, 240, 30)]
STEP_S = 3.0


def caps_str(w: int, h: int, fps: int) -> str:
    return f"video/x-raw,format=I420,width={w},height={h},framerate={fps}/1,pixel-aspect-ratio=1/1"


def run(mode: str) -> bool:
    pipe = Gst.parse_launch(
        "videotestsrc is-live=true pattern=ball ! video/x-raw,width=1280,height=720,framerate=30/1 "
        "! videorate drop-only=true ! videoconvertscale "
        f'! capsfilter name=cf caps-change-mode={mode} caps="{caps_str(*STEPS[0])}" '
        "! x264enc name=enc tune=zerolatency speed-preset=ultrafast threads=2 key-int-max=60 bitrate=800 "
        "! h264parse name=parse ! video/x-h264,alignment=au,stream-format=byte-stream "
        "! avdec_h264 ! appsink name=sink emit-signals=false sync=false max-buffers=4 drop=true"
    )
    cf = pipe.get_by_name("cf")
    parse = pipe.get_by_name("parse")
    sink = pipe.get_by_name("sink")

    lock = threading.Lock()
    state = {
        "changed_at": 0.0,
        "want": STEPS[0],
        "seen_at": None,
        "first_enc_key": None,
        "enc_after_change": False,
        "frames": [],
    }
    errors: list[str] = []

    def enc_probe(_pad, info):
        buf = info.get_buffer()
        with lock:
            if state["enc_after_change"]:
                state["first_enc_key"] = not buf.has_flags(Gst.BufferFlags.DELTA_UNIT)
                state["enc_after_change"] = False
        return Gst.PadProbeReturn.OK

    parse.get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, enc_probe)

    def pull_loop():
        while running[0]:
            sample = sink.emit("try-pull-sample", 100 * Gst.MSECOND)
            if sample is None:
                continue
            s = sample.get_caps().get_structure(0)
            w, h = s.get_value("width"), s.get_value("height")
            now = time.monotonic()
            with lock:
                state["frames"].append((now, w, h))
                if state["seen_at"] is None and (w, h) == state["want"][:2]:
                    state["seen_at"] = now

    def on_message(_bus, msg):
        if msg.type == Gst.MessageType.ERROR:
            err, dbg = msg.parse_error()
            errors.append(f"{err.message} | {dbg}")
        return True

    bus = pipe.get_bus()
    running = [True]
    pipe.set_state(Gst.State.PLAYING)
    puller = threading.Thread(target=pull_loop, daemon=True)
    puller.start()

    ok = True
    print(f"--- caps-change-mode={mode}")
    for i, (w, h, fps) in enumerate(STEPS):
        with lock:
            state.update(
                changed_at=time.monotonic(),
                want=(w, h, fps),
                seen_at=None,
                first_enc_key=None,
                enc_after_change=True,
                frames=[],
            )
        if i > 0:
            cf.set_property("caps", Gst.Caps.from_string(caps_str(w, h, fps)))
        end = time.monotonic() + STEP_S
        while time.monotonic() < end:
            msg = bus.timed_pop_filtered(50 * Gst.MSECOND, Gst.MessageType.ERROR)
            if msg:
                on_message(bus, msg)
        with lock:
            t0 = state["changed_at"]
            seen = state["seen_at"]
            frames = [f for f in state["frames"] if f[0] >= end - 2.0 and (f[1], f[2]) == (w, h)]
            key = state["first_enc_key"]
        latency_ms = None if seen is None else (seen - t0) * 1000
        fps_meas = len(frames) / 2.0
        fps_ok = abs(fps_meas - fps) <= 0.1 * fps + 0.5
        lat_ok = i == 0 or (latency_ms is not None and latency_ms <= 500)
        print(
            f"  step {w}x{h}@{fps}: new-size latency={latency_ms if latency_ms is None else round(latency_ms)}ms "
            f"first-encoded-after-change-keyframe={key} measured_fps={fps_meas:.1f} "
            f"{'OK' if fps_ok and lat_ok and key else 'FAIL'}"
        )
        ok &= fps_ok and lat_ok and bool(key)
    running[0] = False
    puller.join(1)
    pipe.set_state(Gst.State.NULL)
    print(f"  bus errors: {len(errors)}")
    for e in errors:
        print(f"    {e[:200]}")
    return ok and not errors


def main() -> int:
    Gst.init(None)
    GLib.set_prgname("caps-change-spike")
    results = {mode: run(mode) for mode in ("immediate", "delayed")}
    print("RESULT:", results)
    return 0 if any(results.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
