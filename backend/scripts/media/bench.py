"""T7.1: encode-capacity benchmark for the media graph (K RTSP sources x M TrackBins per preset/encoder).

Run inside the backend image with MediaMTX streams up (make up && make stream start door office chair lpr):

    docker compose --profile backend run --rm --no-deps -e MEDIA_ENABLED=false backend \
        uv run --no-sync python scripts/media/bench.py --paths door,office,chair,lpr \
        --tracks 4,8,16,32 --presets LOW,MEDIUM,HIGH --encoders x264 --duration 60 --csv bench.csv

Add `-f docker-compose.yml -f docker-compose.va.yml` (both before `--profile`) and `--encoders x264,va`
for the VA-API rows.

What it builds is the production data plane minus WebRTC: the engine's own SourceBin (rtspsrc -> decode ->
raw tee) and TrackBin (rate/scale/encode/payload) classes, with each track ending in a fakesink after
the payloader. DTLS/SRTP and ICE are left out on purpose: their cost scales with bytes sent, not pixels
encoded, and a loopback peer would put the receiver's decode on the same CPU being measured.

Each configuration runs in a fresh pipeline: `warmup` seconds to let decoders and rate control settle,
then `duration` seconds of measurement. Per configuration it records process CPU (cores used and % of the
machine), RSS, GPU busy % (Intel RC6 / AMD sysfs via app.metrics.gpu, empty if unavailable), per-track
out_fps vs target (min and mean ratio) and encode latency p50/p95 (worst track). A configuration is
"sustained" when every track holds >= 95% of its target fps and CPU stays <= 80% of the machine.
"""

import argparse
import asyncio
import csv
import ctypes
import gc
import os
import resource
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import gi  # noqa: E402

gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402

from app.media.bridge import GstBridge  # noqa: E402
from app.media.config import MediaSettings  # noqa: E402
from app.media.engine import init_gstreamer  # noqa: E402
from app.media.events import TrackConfig  # noqa: E402
from app.media.gst.encoders import make_encoder  # noqa: E402
from app.media.gst.ingest import default_ingest_factory  # noqa: E402
from app.media.gst.source_bin import SourceBin  # noqa: E402
from app.media.gst.track_bin import TrackBin  # noqa: E402
from app.media.policy import PRESETS, SourceInfo, TrackConfigPolicy  # noqa: E402
from app.metrics.gpu import detect_gpu_provider  # noqa: E402

RTSP_BASE = os.environ.get("RTSP_BASE", "rtsp://127.0.0.1:8554")
SUSTAINED_FPS_RATIO = 0.95
SUSTAINED_CPU_PCT = 80.0


@dataclass
class Row:
    encoder: str
    preset: str
    tracks: int
    pixel_rate_mpx: float
    cpu_cores: float
    cpu_pct: float
    rss_base_mb: float  # process RSS (after gc + malloc_trim) before this configuration's graph
    rss_delta_mb: float  # RSS growth from that baseline to the end of the measurement
    gpu_pct: float | None
    fps_min_ratio: float
    fps_mean_ratio: float
    enc_p50_ms: float
    enc_p95_ms: float
    sustained: bool


class Graph:
    """One measurement pipeline; every method runs on the bridge's GLib thread."""

    def __init__(self, bridge: GstBridge, settings: MediaSettings, paths: list[str]) -> None:
        self.bridge = bridge
        self.settings = settings
        self.paths = paths
        self.sources: list[SourceBin] = []
        self.tracks: list[tuple[TrackBin, TrackConfig]] = []
        self.errors: list[str] = []

    def start(self) -> None:
        self.pipe = Gst.Pipeline.new("bench")
        bus = self.pipe.get_bus()
        bus.add_signal_watch()
        self._bus_handler = bus.connect("message::error", self._on_error)
        for path in self.paths:
            src = SourceBin(
                uuid.uuid4(),
                f"{RTSP_BASE}/{path}",
                pipeline=self.pipe,
                settings=self.settings,
                ingest_factory=default_ingest_factory,
                post_to_glib=self.bridge.run_on_glib,
            )
            src.start_ingest()
            self.sources.append(src)
        self.pipe.set_state(Gst.State.PLAYING)

    def _on_error(self, _bus: Gst.Bus, msg: Gst.Message) -> None:
        self.errors.append(msg.parse_error()[0].message)

    def infos(self) -> list[SourceInfo | None]:
        return [s.info for s in self.sources]

    def add_tracks(self, preset: TrackConfig, count: int, measured_fps: list[float]) -> None:
        policy = TrackConfigPolicy(self.settings)
        encoder = make_encoder(self.settings)
        for i in range(len(self.tracks), len(self.tracks) + count):
            src = self.sources[i % len(self.sources)]
            info = src.info
            if info is not None and info.fps_num == 0:
                # Same substitution the engine makes for variable-rate caps (engine._publish_stats).
                info = SourceInfo(info.width, info.height, round(measured_fps[i % len(self.sources)]), 1)
            config = policy.normalize(preset, info)
            tb = TrackBin(
                f"bench-{i}",
                config,
                info,
                settings=self.settings,
                encoder=encoder,
                profile_level_id=policy.level.profile_level_id,
                post_to_glib=self.bridge.run_on_glib,
                on_output_caps=lambda *_: None,
            )
            sink = Gst.ElementFactory.make("fakesink")
            # Live sources already pace the graph; clock sync would only add wakeups to the measurement.
            sink.set_property("sync", False)
            # A sink added to a PLAYING pipeline with async=true makes the pipeline lose its state and
            # wait for that sink to preroll, pausing every other branch: tracks collapsed to 1/16 of
            # their rate at 16 tracks. webrtcbin's nicesink is async=false, so this mirrors production.
            sink.set_property("async", False)
            self.pipe.add(tb.bin)
            self.pipe.add(sink)
            tb.src_pad.link(sink.get_static_pad("sink"))
            sink.sync_state_with_parent()
            tb.bin.sync_state_with_parent()
            if src.acquire_tee_pad().link(tb.sink_pad) != Gst.PadLinkReturn.OK:
                raise RuntimeError("tee -> TrackBin link failed")
            self.tracks.append((tb, config))

    def decoded(self) -> list[int]:
        return [s.counters.decoded_frames for s in self.sources]

    def frames(self) -> list[int]:
        return [tb.counters.frames for tb, _ in self.tracks]

    def latencies(self) -> list[dict[str, float]]:
        return [tb.stats() for tb, _ in self.tracks]

    def stop(self) -> None:
        self.pipe.set_state(Gst.State.NULL)
        bus = self.pipe.get_bus()
        # Every closure that points back at this Graph must go, or the pipeline (and each x264 state)
        # survives through a C-level cycle and the next configuration's RSS includes this one.
        bus.disconnect(self._bus_handler)
        bus.remove_signal_watch()
        for tb, _ in self.tracks:
            tb.dispose()
        for src in self.sources:
            src.destroy()


def _cpu_seconds() -> float:
    ru = resource.getrusage(resource.RUSAGE_SELF)
    return ru.ru_utime + ru.ru_stime


def _trimmed_rss_mb() -> float:
    # Without this, glibc keeps freed x264/decoder buffers of earlier configurations mapped and the
    # process RSS only ever grows across a run.
    gc.collect()
    ctypes.CDLL("libc.so.6").malloc_trim(0)
    return _rss_mb()


def _rss_mb() -> float:
    with open("/proc/self/statm") as f:
        return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 2**20


async def run_one(
    bridge: GstBridge, encoder: str, preset_name: str, count: int, args: argparse.Namespace
) -> Row:
    settings = MediaSettings(encoder=encoder, budget_pixel_rate=10**12, max_encoder_sessions=10**6)
    rss_base = _trimmed_rss_mb()
    g = Graph(bridge, settings, args.paths)
    await bridge.call(g.start)
    try:
        deadline = time.monotonic() + 15
        while None in await bridge.call(g.infos):
            if time.monotonic() > deadline:
                raise RuntimeError(f"sources never produced caps: {g.errors}")
            await asyncio.sleep(0.2)
        d0, t0 = await bridge.call(g.decoded), time.monotonic()
        await asyncio.sleep(2.0)
        d1, t1 = await bridge.call(g.decoded), time.monotonic()
        measured = [(b - a) / (t1 - t0) for a, b in zip(d0, d1, strict=True)]
        # One track per GLib callback, as the engine does (one build_track command each).
        for _ in range(count):
            await bridge.call(g.add_tracks, PRESETS[preset_name], 1, measured)
        await asyncio.sleep(args.warmup)

        gpu = detect_gpu_provider()
        if gpu is not None:
            gpu.sample()  # RC6/sysfs providers report utilisation since the previous sample
        f0, c0, w0 = await bridge.call(g.frames), _cpu_seconds(), time.monotonic()
        await asyncio.sleep(args.duration)
        f1, c1, w1 = await bridge.call(g.frames), _cpu_seconds(), time.monotonic()
        rss_end = _trimmed_rss_mb()
        gpu_sample = gpu.sample() if gpu is not None else None
        if gpu is not None:
            gpu.close()
        lat = await bridge.call(g.latencies)
        if g.errors:
            print(f"  bus errors: {g.errors[:3]}", file=sys.stderr)
    finally:
        await bridge.call(g.stop)

    wall = w1 - w0
    configs = [c for _, c in g.tracks]
    ratios = [((b - a) / wall) / c.fps for a, b, c in zip(f0, f1, configs, strict=True)] or [1.0]
    cores = (c1 - c0) / wall
    cpu_pct = 100 * cores / (os.cpu_count() or 1)
    p95 = [x["encode_latency_p95_ms"] for x in lat if x["encode_latency_p95_ms"] is not None]
    p50 = [x["encode_latency_p50_ms"] for x in lat if x["encode_latency_p50_ms"] is not None]
    return Row(
        encoder=encoder,
        preset=preset_name,
        tracks=count,
        pixel_rate_mpx=round(sum(c.width * c.height * c.fps for c in configs) / 1e6, 1),
        cpu_cores=round(cores, 2),
        cpu_pct=round(cpu_pct, 1),
        rss_base_mb=round(rss_base, 1),
        rss_delta_mb=round(rss_end - rss_base, 1),
        gpu_pct=None if gpu_sample is None else round(gpu_sample.gpu, 1),
        fps_min_ratio=round(min(ratios), 3),
        fps_mean_ratio=round(sum(ratios) / len(ratios), 3),
        enc_p50_ms=round(max(p50, default=0.0), 1),
        enc_p95_ms=round(max(p95, default=0.0), 1),
        sustained=min(ratios) >= SUSTAINED_FPS_RATIO and cpu_pct <= SUSTAINED_CPU_PCT,
    )


async def main(args: argparse.Namespace) -> list[Row]:
    init_gstreamer()
    bridge = GstBridge(asyncio.get_running_loop())
    bridge.start()
    rows: list[Row] = []
    fields = list(Row.__dataclass_fields__)
    print(" ".join(f"{f:>14}" for f in fields))
    try:
        for encoder in args.encoders:
            # Decode-only baseline: the fixed cost of K warm sources that every row below includes.
            plan = [("LOW", 0)] + [(p, n) for p in args.presets for n in args.tracks]
            saturated: dict[str, int] = {}
            for preset, count in plan:
                if count and preset in saturated:
                    # A larger count of a preset that already saturated only saturates harder.
                    print(f"{'':>14} skip {encoder} {preset} x{count} (saturated at x{saturated[preset]})")
                    continue
                row = await run_one(bridge, encoder, preset, count, args)
                rows.append(row)
                print(" ".join(f"{str(getattr(row, f)):>14}" for f in fields), flush=True)
                if args.stop_when_saturated and count and not row.sustained:
                    saturated[preset] = count
    finally:
        await bridge.stop(5)
    return rows


def _write_csv(path: str, rows: list[Row]) -> None:
    fields = list(Row.__dataclass_fields__)
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(fields)
        for r in rows:
            w.writerow([getattr(r, k) for k in fields])


def _parse() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--paths", default="door,office,chair,lpr", type=lambda s: s.split(","))
    p.add_argument("--tracks", default="4,8,16,32", type=lambda s: [int(x) for x in s.split(",")])
    p.add_argument("--presets", default="LOW,MEDIUM,HIGH", type=lambda s: s.split(","))
    p.add_argument("--encoders", default="x264", type=lambda s: s.split(","))
    p.add_argument("--duration", default=60.0, type=float)
    p.add_argument("--warmup", default=10.0, type=float)
    p.add_argument("--csv", default="")
    p.add_argument("--no-stop-when-saturated", dest="stop_when_saturated", action="store_false", default=True)
    return p.parse_args()


if __name__ == "__main__":
    cli = _parse()
    result = asyncio.run(main(cli))
    if cli.csv:
        _write_csv(cli.csv, result)
