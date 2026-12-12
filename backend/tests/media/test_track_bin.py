"""M3: encoder + TrackBin measured without WebRTC (plan T3.1, T3.2; stream doc §4.2).

Each test builds `test ingest -> tee -> TrackBin(s) -> fakesink` on the bridge's GLib thread and reads the
TrackBin's own counters, so the numbers are what the encoder produced, before any network.
"""

import asyncio
import threading
import time
from contextlib import asynccontextmanager

import pytest

pytest.importorskip("gi")

import gi  # noqa: E402

gi.require_version("Gst", "1.0")
gi.require_version("GstVideo", "1.0")
from gi.repository import GLib, Gst, GstVideo  # noqa: E402

from app.media.bridge import GstBridge  # noqa: E402
from app.media.config import MediaSettings  # noqa: E402
from app.media.engine import init_gstreamer  # noqa: E402
from app.media.events import TrackConfig  # noqa: E402
from app.media.gst.encoders import make_encoder  # noqa: E402
from app.media.gst.ingest import build_test_ingest  # noqa: E402
from app.media.gst.track_bin import TrackBin  # noqa: E402
from app.media.policy import SourceInfo  # noqa: E402
from tests.media._gst_util import TEST_ENCODER  # noqa: E402
from tests.media._util import eventually  # noqa: E402

SRC = SourceInfo(1920, 1080, 30, 1)


class Rig:
    """A pipeline with one test source and any number of TrackBins, driven on the GLib thread."""

    def __init__(self, bridge: GstBridge, settings: MediaSettings, url: str) -> None:
        self.bridge = bridge
        self.settings = settings
        self.url = url
        self.tracks: dict[str, TrackBin] = {}
        self.output_caps: dict[str, tuple] = {}
        self.errors: list[str] = []

    def start(self) -> None:
        self.pipe = Gst.Pipeline.new(None)
        self.ingest = build_test_ingest(self.url)
        self.tee = Gst.ElementFactory.make("tee")
        self.tee.set_property("allow-not-linked", True)
        self.pipe.add(self.ingest)
        self.pipe.add(self.tee)
        self.ingest.get_static_pad("src").link(self.tee.get_static_pad("sink"))
        bus = self.pipe.get_bus()
        bus.add_signal_watch()
        bus.connect("message::error", lambda _b, m: self.errors.append(m.parse_error()[0].message))
        self.pipe.set_state(Gst.State.PLAYING)

    def add_track(self, name: str, config: TrackConfig, settings: MediaSettings | None = None) -> None:
        s = settings or self.settings
        tb = TrackBin(
            name,
            config,
            SRC,
            settings=s,
            encoder=make_encoder(s),
            profile_level_id="42e028",
            post_to_glib=self.bridge.run_on_glib,
            on_output_caps=lambda sub, w, h, n, d: self.output_caps.__setitem__(sub, (w, h, n, d)),
        )
        sink = Gst.ElementFactory.make("fakesink")
        sink.set_property("sync", False)
        self.pipe.add(tb.bin)
        self.pipe.add(sink)
        tb.src_pad.link(sink.get_static_pad("sink"))
        sink.sync_state_with_parent()
        tb.bin.sync_state_with_parent()
        self.tee.request_pad_simple("src_%u").link(tb.sink_pad)
        self.tracks[name] = tb

    def stop(self) -> None:
        self.pipe.set_state(Gst.State.NULL)
        self.pipe.get_bus().remove_signal_watch()


@asynccontextmanager
async def rig(url: str, settings: MediaSettings | None = None):
    init_gstreamer()
    bridge = GstBridge(asyncio.get_running_loop(), heartbeat_interval_ms=50)
    bridge.start()
    r = Rig(bridge, settings or MediaSettings(encoder=TEST_ENCODER), url)
    await bridge.call(r.start)
    try:
        yield r
    finally:
        await bridge.call(r.stop)
        await bridge.stop(3)


def frames_over(tb: TrackBin, seconds: float) -> float:
    start = tb.counters.frames
    time.sleep(seconds)
    return (tb.counters.frames - start) / seconds


async def test_encoder_first_keyframe_no_bframes_constrained_baseline():
    """T3.1: first encoded buffer is a keyframe; DTS == PTS for 300 frames; caps say constrained-baseline."""
    seen: list[tuple[int, int, bool]] = []
    caps: list[str] = []
    async with rig("test://ball?width=1280&height=720&fps=30") as r:

        def build() -> None:
            r.add_track("t", TrackConfig(1280, 720, 30, 1500))
            pad = r.tracks["t"].encoder_elements[-1].get_static_pad("src")
            pad.add_probe(
                Gst.PadProbeType.BUFFER,
                lambda _p, i: (
                    seen.append(
                        (
                            i.get_buffer().pts,
                            i.get_buffer().dts,
                            i.get_buffer().has_flags(Gst.BufferFlags.DELTA_UNIT),
                        )
                    )
                    or Gst.PadProbeReturn.OK
                ),
            )
            pad.add_probe(
                Gst.PadProbeType.EVENT_DOWNSTREAM,
                lambda _p, i: (
                    (
                        caps.append(i.get_event().parse_caps().to_string())
                        if i.get_event().type == Gst.EventType.CAPS
                        else None
                    )
                    or Gst.PadProbeReturn.OK
                ),
            )

        await r.bridge.call(build)
        await eventually(lambda: len(seen) >= 300, 20, interval_s=0.1)
    assert seen[0][2] is False, "first encoded buffer must be a keyframe"
    assert all(dts == pts for pts, dts, _ in seen[:300]), "B-frames detected (DTS != PTS)"
    assert any("profile=(string)constrained-baseline" in c for c in caps), caps


async def test_track_output_fps_and_caps():
    """T3.2: 1080p30 source -> 640x360@5 track: 5 +- 0.5 fps and the right output caps."""
    async with rig("test://ball?width=1920&height=1080&fps=30") as r:
        await r.bridge.call(r.add_track, "t", TrackConfig(640, 360, 5, 400))
        await asyncio.sleep(1.0)
        fps = await asyncio.to_thread(frames_over, r.tracks["t"], 4.0)
        print(f"out fps={fps:.2f} caps={r.output_caps}")
        assert abs(fps - 5) <= 0.5
        assert r.output_caps["t"][:2] == (640, 360)
        assert not r.errors


async def test_encode_latency_720p15():
    """T3.2: convert+scale+encode latency p95 <= 50 ms at 720p15 (x264 ultrafast zerolatency)."""
    async with rig("test://snow?width=1920&height=1080&fps=30") as r:
        await r.bridge.call(r.add_track, "t", TrackConfig(1280, 720, 15, 1200))
        await asyncio.sleep(5.0)
        stats = r.tracks["t"].stats()
        print(f"encode latency p50={stats['encode_latency_p50_ms']}ms p95={stats['encode_latency_p95_ms']}ms")
        assert stats["encode_latency_p95_ms"] is not None
        assert stats["encode_latency_p95_ms"] <= 50


def _send_pli(tb: TrackBin, stop: threading.Event) -> bool:
    # What webrtcbin does on an RTCP PLI from the browser: an upstream force-key-unit event at the track src.
    tb.src_pad.send_event(GstVideo.video_event_new_upstream_force_key_unit(Gst.CLOCK_TIME_NONE, True, 0))
    return GLib.SOURCE_REMOVE if stop.is_set() else GLib.SOURCE_CONTINUE


async def test_pli_is_rate_limited():
    """T3.2: 10 PLI/s for 4 s -> at most ~1 forced keyframe/s (+ the regular 2 s GOP)."""
    results = {}
    for label, interval in (("limited", 1.0), ("unlimited", 0.0)):
        settings = MediaSettings(encoder=TEST_ENCODER, force_key_unit_min_interval_s=interval)
        async with rig("test://ball?width=1280&height=720&fps=30", settings) as r:
            await r.bridge.call(r.add_track, "t", TrackConfig(640, 360, 30, 800))
            await asyncio.sleep(1.0)
            tb = r.tracks["t"]
            before = tb.counters.keyframes
            stop = threading.Event()
            await r.bridge.call(GLib.timeout_add, 100, _send_pli, tb, stop)
            await asyncio.sleep(4.0)
            stop.set()
            results[label] = tb.counters.keyframes - before
    print(f"keyframes in 4 s with 10 PLI/s: {results}")
    assert results["limited"] <= 4 + 2 + 1  # 1/s from PLI + 2 GOP keyframes + one boundary
    if make_encoder(MediaSettings(encoder=TEST_ENCODER)).honors_force_key_unit:
        assert results["unlimited"] > 2 * results["limited"]
    else:
        # Documented limitation (stream doc §8): PLI cannot force an IDR, only GOP keyframes come out.
        assert results["unlimited"] <= 2 + 1


async def test_blocked_sibling_track_does_not_stall_others():
    """T3.2 / ADR-09: a track whose output is blocked must not slow its siblings (leaky queue isolation)."""
    async with rig("test://ball?width=1280&height=720&fps=30") as r:
        await r.bridge.call(r.add_track, "a", TrackConfig(640, 360, 30, 800))
        await r.bridge.call(r.add_track, "b", TrackConfig(640, 360, 30, 800))
        await asyncio.sleep(1.0)
        baseline = await asyncio.to_thread(frames_over, r.tracks["a"], 2.0)

        def block_b() -> int:
            return r.tracks["b"].src_pad.add_probe(
                Gst.PadProbeType.BLOCK_DOWNSTREAM, lambda *_: Gst.PadProbeReturn.OK
            )

        probe_id = await r.bridge.call(block_b)
        await asyncio.sleep(0.5)
        b_before = r.tracks["b"].counters.frames
        during = await asyncio.to_thread(frames_over, r.tracks["a"], 3.0)
        b_progress = r.tracks["b"].counters.frames - b_before
        print(f"track a fps: baseline={baseline:.1f} while b blocked={during:.1f}; b frames={b_progress}")
        assert abs(during - baseline) <= 0.1 * baseline
        assert b_progress <= 2
        await r.bridge.call(r.tracks["b"].src_pad.remove_probe, probe_id)
