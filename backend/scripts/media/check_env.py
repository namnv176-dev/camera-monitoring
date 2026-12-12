"""T0.1: verify the runtime has every GStreamer element the media engine builds.

Run inside the backend image:
    docker compose --profile backend run --rm --no-deps backend \
        uv run --no-sync python scripts/media/check_env.py

Exit code 0 only if every required element exists. Optional elements (hardware encoders) are reported
but never fail the check, because the engine falls back to software when they are missing.
"""

import sys

import gi

gi.require_version("Gst", "1.0")
from gi.repository import GObject, Gst  # noqa: E402

REQUIRED = [
    "rtspsrc",
    "rtph264depay",
    "h264parse",
    "avdec_h264",
    "tee",
    "queue",
    "videorate",
    "videoconvertscale",
    "capsfilter",
    "x264enc",
    "rtph264pay",
    "webrtcbin",
    "nicesrc",
    "nicesink",
    "dtlssrtpenc",
    "videotestsrc",
    "appsink",
    "fakesink",
]
OPTIONAL = ["vah264enc", "vah264dec", "vapostproc", "vah264lpenc"]

# (element, property): properties the engine changes while PLAYING (stream doc §6.3).
RUNTIME_PROPS = [("x264enc", "bitrate"), ("capsfilter", "caps"), ("vah264enc", "bitrate")]


def main() -> int:
    Gst.init(None)
    print(f"GStreamer {Gst.version_string()}")
    missing = []
    for name in REQUIRED + OPTIONAL:
        factory = Gst.ElementFactory.find(name)
        required = name in REQUIRED
        if factory is None:
            print(f"  {'MISSING' if required else 'absent '}  {name}{'' if required else ' (optional)'}")
            if required:
                missing.append(name)
            continue
        plugin = factory.get_plugin()
        version = plugin.get_version() if plugin else "?"
        print(f"  OK       {name:<18} {plugin.get_name() if plugin else '?':<14} {version}")

    print("Runtime-mutable properties (GST_PARAM_MUTABLE_PLAYING):")
    for element, prop in RUNTIME_PROPS:
        factory = Gst.ElementFactory.find(element)
        if factory is None:
            print(f"  {element}.{prop}: element absent")
            continue
        el = factory.create(None)
        spec = el.find_property(prop)
        if spec is None:
            print(f"  {element}.{prop}: no such property")
            continue
        mutable_playing = bool(spec.flags & Gst.PARAM_MUTABLE_PLAYING)
        writable = bool(spec.flags & GObject.ParamFlags.WRITABLE)
        print(f"  {element}.{prop}: writable={writable} mutable_playing={mutable_playing}")

    if missing:
        print(f"FAIL: missing required elements: {', '.join(missing)}")
        return 1
    print("PASS: all required elements present")
    return 0


if __name__ == "__main__":
    sys.exit(main())
